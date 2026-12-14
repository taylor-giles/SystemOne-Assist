"""Conversation agent: the decision model decides, Home Assistant acts, the LLM only writes the reply."""

from __future__ import annotations

import logging
import time
from typing import Literal

from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .actions import Executor
from .aliases import Named, rewrite
from .catalog import CATEGORY, category_of, device_label, make_state
from .const import DOMAIN
from .llm import RecordingLLM
from .pipeline import Device, Plan, decide, make_asker
from .record import EVENT, format_record
from .services import ServiceCatalog
from .servers import ServerError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([AssistConversationEntity(entry)])


async def build_home(hass: HomeAssistant,
                     user_input: conversation.ConversationInput) -> tuple[list[Device], str | None]:
    """The Assist-exposed devices the decision model may choose from, each with its actions as Home Assistant
    describes them (services.py), and the area of the satellite that heard the request (None from
    the phone app or a text chat)."""
    ent_reg, dev_reg, area_reg = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)

    def area_of(entity_id: str | None = None, device_id: str | None = None) -> str | None:
        area_id = None
        if entity_id and (entry := ent_reg.async_get(entity_id)):
            area_id = entry.area_id
            device_id = device_id or entry.device_id
        if not area_id and device_id and (device := dev_reg.async_get(device_id)):
            area_id = device.area_id
        area = area_reg.async_get_area(area_id) if area_id else None
        return area.name if area else None

    exposed = [s for s in hass.states.async_all()
               if s.domain in CATEGORY and async_should_expose(hass, conversation.DOMAIN, s.entity_id)]
    services = await ServiceCatalog.load(hass, {s.domain for s in exposed})
    devices, seen = [], set()
    for state in exposed:
        area = area_of(entity_id=state.entity_id)
        label = device_label(state.name, area)
        n = 2
        while label in seen:  # two devices with the same name in the same area
            label = f"{device_label(state.name, area)} ({n})"
            n += 1
        seen.add(label)
        devices.append(Device(entity_id=state.entity_id, label=label, name=state.name,
                              cat=category_of(state.domain), area=area, domain=state.domain,
                              actions=services.actions_for(state)))
    user_area = None
    if user_input.satellite_id:
        user_area = area_of(entity_id=user_input.satellite_id)
    if not user_area and user_input.device_id:
        user_area = area_of(device_id=user_input.device_id)
    return devices, user_area


def rewrite_aliases(hass: HomeAssistant, user_input: conversation.ConversationInput,
                    text: str) -> tuple[str, list[dict]]:
    """The request with the aliases Home Assistant knows (entity and area aliases) replaced by the real names
    (aliases.py). Which device an alias means is decided by HA's own matcher, preferring the satellite's area."""
    ent_reg, dev_reg, area_reg = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    states = [s for s in hass.states.async_all()
              if s.domain in CATEGORY and async_should_expose(hass, conversation.DOMAIN, s.entity_id)]
    entities = []
    for s in states:
        known = intent.async_get_entity_aliases(hass, ent_reg.async_get(s.entity_id), state=s)
        entities.append(Named(s.entity_id, s.name, [a for a in known if a.strip().lower() != s.name.strip().lower()]))
    areas = [Named(a.id, a.name, list(a.aliases)) for a in area_reg.async_list_areas()]
    if not any(n.aliases for n in entities + areas):
        return text, []
    area_id = None
    if user_input.satellite_id and (entry := ent_reg.async_get(user_input.satellite_id)):
        area_id = entry.area_id or (dev_reg.async_get(entry.device_id).area_id if entry.device_id and
                                    dev_reg.async_get(entry.device_id) else None)
    if not area_id and user_input.device_id and (device := dev_reg.async_get(user_input.device_id)):
        area_id = device.area_id

    def resolve(phrase: str) -> str | None:
        found = intent.async_match_targets(
            hass, intent.MatchTargetsConstraints(name=phrase, assistant=conversation.DOMAIN),
            intent.MatchTargetsPreferences(area_id=area_id), states=states)
        return found.states[0].entity_id if found.is_match and len(found.states) == 1 else None

    return rewrite(text, entities, areas, resolve)


class AssistConversationEntity(conversation.ConversationEntity, conversation.AbstractConversationAgent):
    """System One Assist conversation agent."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = conversation.ConversationEntityFeature.CONTROL

    def __init__(self, entry: ConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
                                            manufacturer="System One Assist", entry_type=DeviceEntryType.SERVICE)

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return MATCH_ALL

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)

    async def async_will_remove_from_hass(self) -> None:
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

    async def _async_handle_message(self, user_input: conversation.ConversationInput,
                                    chat_log: conversation.ChatLog) -> conversation.ConversationResult:
        start = time.monotonic()
        runtime = self.entry.runtime_data
        devices, user_area = await build_home(self.hass, user_input)
        events: list[dict] = []   # every step of this request, in order (see record.py)
        rewrite_start = time.monotonic()
        text, alias_notes = rewrite_aliases(self.hass, user_input, user_input.text)
        if alias_notes:
            events.append({"kind": "rewrite", "request": user_input.text, "rewritten": text, "notes": alias_notes,
                           "ms": round((time.monotonic() - rewrite_start) * 1000)})
        state = make_state(text, user_area)
        llm = RecordingLLM(runtime.llm, events)
        pinned = runtime.decision.pinned()
        facts: list[str] = []
        error = None
        try:
            plan = await decide(state, devices, make_asker(pinned, state, runtime.decision_model, runtime.decision_params), events=events)
        except ServerError as err:
            _LOGGER.error("Decision model failed: %s %s", err, err.errors)
            plan = Plan(kind="error", events=events)
            error = f"Decision model: {err} {err.errors}"
        _LOGGER.debug("Decision for %r: %s | %s (%d calls)", state, plan.kind, " | ".join(plan.trace), plan.calls)

        if plan.kind == "error":
            reply = "No action taken - decision model unreachable."
        else:
            if plan.kind == "conversation":
                messages = self._history(chat_log, runtime.prompt, runtime.history_messages)
            else:
                if plan.kind == "actions":
                    outcome = await Executor(self.hass, llm, user_input.text, user_input.context, events).run(plan.steps)
                    facts = outcome.facts
                elif plan.kind == "cannot":
                    facts = ["This request is not something this smart home can do (no suitable device, or not a "
                             "smart home task). Nothing was done. Say so briefly."]
                elif plan.kind == "not_sure":
                    names = [d.name + (f" in the {d.area}" if d.area else "") for d in devices if d.cat in plan.not_sure]
                    facts = ["It is unclear which device the user means, so nothing was done. Ask which one they mean. "
                             f"Candidates: {', '.join(names[:8])}."]
                else:
                    facts = ["No matching device was found, so nothing was done. Say so briefly."]
                messages = [{"role": "system", "content": runtime.prompt},
                            {"role": "user", "content": f"The user said: \"{user_input.text}\"\nWhat happened:\n- "
                                                        + "\n- ".join(facts) + "\nWrite the reply to the user."}]
            try:
                reply = await llm.reply(messages)
            except ServerError as err:
                _LOGGER.error("LLM failed: %s %s", err, err.errors)
                reply = " ".join(facts) if facts else "Language model unreachable."
                error = f"LLM: {err} {err.errors}"
        reply = reply or "Done."

        record = {"request": user_input.text, "satellite_area": user_area, "state": state, "plan": plan.kind,
                  "decision_calls": plan.calls, "decision_server": pinned.url, "trace": plan.trace, "steps": events,
                  "facts": facts, "reply": reply, "error": error, "ms": round((time.monotonic() - start) * 1000),
                  "conversation_id": chat_log.conversation_id, "device_id": user_input.device_id,
                  "satellite_id": user_input.satellite_id}
        self.hass.data[DOMAIN]["history"].add(record, user_input.context.id)   # stamps record with id and time
        self.hass.bus.async_fire(EVENT, record, context=user_input.context)
        conversation.async_conversation_trace_append(conversation.ConversationTraceEventType.AGENT_DETAIL, record)
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("%s", format_record(record))
        return self._result(user_input, chat_log, reply)

    def _history(self, chat_log: conversation.ChatLog, prompt: str, history_messages: int) -> list[dict]:
        said = [c for c in chat_log.content if c.role in ("user", "assistant") and c.content]
        messages = [{"role": "system", "content": prompt}]
        messages += [{"role": c.role, "content": c.content} for c in said[-(history_messages + 1):]]
        return messages

    def _result(self, user_input: conversation.ConversationInput, chat_log: conversation.ChatLog,
                reply: str) -> conversation.ConversationResult:
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=reply))
        return conversation.async_get_result_from_chat_log(user_input, chat_log)
