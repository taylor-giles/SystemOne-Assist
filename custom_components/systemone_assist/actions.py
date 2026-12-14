"""Execute a plan through Home Assistant services, and describe states.

The decision model has already decided which actions to call on which devices. Now:
  * an action with no settings to fill is called as it is;
  * the values of the chosen settings, plus any required ones, are asked of the LLM in one call
    per device and action, under the JSON schema built from HA's own field definitions
    (services.py), and checked and clamped against it (services.coerce);
  * a constant setting (HA "constant" selector) is used without asking the LLM;
  * the service call is checked by HA itself; a rejected call becomes a "failed" fact.
Calls run with turn_on first and turn_off last, so "turn on the speaker and play jazz" works.
Every outcome becomes a plain-English fact for the reply.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol

from homeassistant.components.light.const import ATTR_SUPPORTED_COLOR_MODES
from homeassistant.const import (ATTR_ASSUMED_STATE, ATTR_ATTRIBUTION, ATTR_DEVICE_CLASS, ATTR_EDITABLE,
                                 ATTR_ENTITY_ID, ATTR_ENTITY_PICTURE, ATTR_FRIENDLY_NAME, ATTR_ICON, ATTR_ID,
                                 ATTR_RESTORED, ATTR_SUPPORTED_FEATURES, ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE,
                                 STATE_UNKNOWN)
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.translation import async_get_translations

from .catalog import CHECK_STATE
from .display import show
from .llm import LLMClient
from .pipeline import Action, Device, Step
from .servers import ServerError
from .services import coerce

_LOGGER = logging.getLogger(__name__)

DETAIL_LIMIT = 600   # characters of attributes in a state report
QUERY_LIMIT = 1500   # characters of a data-returning service's answer

# attributes left out of the device state shown to the LLM (noise, or not about this request)
HIDDEN_ATTRS = {ATTR_FRIENDLY_NAME, ATTR_ICON, ATTR_ENTITY_PICTURE, ATTR_ATTRIBUTION, ATTR_SUPPORTED_FEATURES,
                ATTR_ASSUMED_STATE, ATTR_DEVICE_CLASS, ATTR_RESTORED, ATTR_EDITABLE, ATTR_ID,
                ATTR_SUPPORTED_COLOR_MODES}


@dataclass
class Outcome:
    facts: list[str] = field(default_factory=list)   # for the reply LLM
    changed: list[str] = field(default_factory=list)  # entity ids acted on
    failed: list[str] = field(default_factory=list)


def state_summary(state: State, limit: int = 900) -> str:
    """The entity's state and attributes, compactly, for the LLM's value questions."""
    attrs = {k: v for k, v in state.attributes.items() if k not in HIDDEN_ATTRS and v is not None}
    text = f"state={state.state}; " + json.dumps(attrs, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "..."


def _order(service: str) -> int:
    return 0 if service.endswith(".turn_on") else 2 if service.endswith(".turn_off") else 1


class Executor:
    def __init__(self, hass: HomeAssistant, llm: LLMClient | None, request: str, context: Context,
                 events: list[dict] | None = None) -> None:
        self.hass, self.llm, self.request, self.context = hass, llm, request, context
        self.events = events if events is not None else []  # the request's record: state checks, service calls

    async def run(self, steps: list[Step]) -> Outcome:
        out = Outcome()
        by_device: dict[str, list[Step]] = {}
        for step in steps:
            by_device.setdefault(step.device.entity_id, []).append(step)
        for entity_id, dsteps in by_device.items():
            device = dsteps[0].device
            state = self.hass.states.get(entity_id)
            if state is None or state.state == STATE_UNAVAILABLE:
                out.facts.append(f"{device.name} is unavailable, so nothing was done to it.")
                out.failed.append(entity_id)
                continue
            if any(s.action == CHECK_STATE for s in dsteps):
                out.facts.append(await self.describe(device, state))
                self.events.append({"kind": "state", "entity_id": entity_id, "fact": out.facts[-1]})
                for query in device.queries:
                    await self._query(device, state, query, out)
            # one call per action; the same action picked twice (per-device re-ask) is merged
            todo: dict[str, tuple[Action, list[str]]] = {}
            for step in dsteps:
                if step.action == CHECK_STATE:
                    continue
                act = device.action(step.action)
                if act is None:
                    out.facts.append(f"{device.name} cannot '{step.action}', so that was not done.")
                    out.failed.append(entity_id)
                    self.events.append({"kind": "skipped", "entity_id": entity_id, "action": step.action,
                                        "reason": "the device does not offer this action"})
                    continue
                keys = todo.get(act.service, (act, []))[1]
                todo[act.service] = (act, list(dict.fromkeys(keys + step.fields)))
            for service in sorted(todo, key=_order):
                act, keys = todo[service]
                try:
                    data = await self._data(device, state, act, keys)
                except ValueError as err:
                    out.facts.append(f"Could not '{act.name}' on {device.name}: {err}.")
                    out.failed.append(entity_id)
                    self.events.append({"kind": "skipped", "entity_id": entity_id, "action": act.name,
                                        "reason": str(err)})
                    continue
                await self._call(device, act, data, out)
        return out

    async def _data(self, device: Device, state: State, act: Action, keys: list[str]) -> dict[str, Any]:
        """Service data: constants as they are, the rest from the LLM under HA's schemas."""
        chosen = [f for f in act.fields if f.required or f.key in keys]
        data = {f.key: f.fixed for f in chosen if f.schema is None}
        ask = [f for f in chosen if f.schema is not None]
        if not ask:
            return data
        if self.llm is None:
            raise ValueError("no language model is configured to work out the values")
        schema = {"type": "object", "properties": {f.key: f.schema for f in ask}, "required": [f.key for f in ask]}
        instruction = (f"The device is the {device.label}. The action is '{act.name}' ({act.service}). Give the "
                       f"value of each setting as the request asks. A relative change is relative to the device's "
                       f"current state: {state_summary(state)}")
        try:
            value = await self.llm.extract(instruction, self.request, schema)
        except ServerError as err:
            raise ValueError(f"the language model was unreachable ({err})") from err
        for f in ask:
            if f.key not in value:
                raise ValueError(f"the value of '{f.name}' could not be worked out from the request")
            try:
                data[f.key] = coerce(value[f.key], f.schema)
            except ValueError as err:
                raise ValueError(f"the value of '{f.name}' was unusable ({err})") from err
        return data

    async def _call(self, device: Device, act: Action, data: dict, out: Outcome) -> None:
        domain, name = act.service.split(".", 1)
        event = {"kind": "service", "service": act.service, "entity_id": device.entity_id, "data": dict(data),
                 "for": [act.name]}
        self.events.append(event)
        start = time.monotonic()
        try:
            await self.hass.services.async_call(domain, name, dict(data), blocking=True, context=self.context,
                                                target={ATTR_ENTITY_ID: device.entity_id})
            out.facts.append(f"Did '{act.name}' on {device.name}" + (f" with {data}" if data else "") + ".")
            out.changed.append(device.entity_id)
            event["result"] = "ok"
        except (HomeAssistantError, ValueError, vol.Invalid) as err:  # vol.Invalid: HA rejected the data
            out.facts.append(f"Failed to '{act.name}' on {device.name}: {err}.")
            out.failed.append(device.entity_id)
            event["result"] = f"failed: {err}"
        event["ms"] = round((time.monotonic() - start) * 1000)

    async def _query(self, device: Device, state: State, act: Action, out: Outcome) -> None:
        """Read what a data-returning service (a forecast, say) says about the device. Its required
        values come from the LLM like any action's; when they cannot be worked out, it is skipped."""
        event = {"kind": "service", "service": act.service, "entity_id": device.entity_id, "for": [act.name]}
        try:
            data = await self._data(device, state, act, [])
        except ValueError as err:
            self.events.append({"kind": "skipped", "entity_id": device.entity_id, "action": act.name,
                                "reason": str(err)})
            return
        event["data"] = dict(data)
        self.events.append(event)
        domain, name = act.service.split(".", 1)
        start = time.monotonic()
        try:
            response = await self.hass.services.async_call(domain, name, dict(data), blocking=True,
                                                           return_response=True, context=self.context,
                                                           target={ATTR_ENTITY_ID: device.entity_id})
            answer = (response or {}).get(device.entity_id, response)
            text = json.dumps(answer, default=str, ensure_ascii=False, separators=(",", ":"))
            out.facts.append(f"{act.name} for {device.name}: " + (text if len(text) <= QUERY_LIMIT
                                                                   else text[:QUERY_LIMIT] + "..."))
            event["result"] = "ok"
        except (HomeAssistantError, ValueError, vol.Invalid) as err:
            event["result"] = f"failed: {err}"
        event["ms"] = round((time.monotonic() - start) * 1000)

    async def describe(self, device: Device, state: State) -> str:
        """A plain-English description of a device's current state, for the reply."""
        name, attrs = device.name, state.attributes
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return f"{name}: state is {state.state}."
        tr = await async_get_translations(self.hass, "en", "entity_component", {state.domain})
        base = f"component.{state.domain}.entity_component"
        device_class = attrs.get(ATTR_DEVICE_CLASS) or "_"
        value = (tr.get(f"{base}.{device_class}.state.{state.state}") or tr.get(f"{base}._.state.{state.state}")
                 or state.state)
        unit = attrs.get(ATTR_UNIT_OF_MEASUREMENT)
        shown = []
        for key, val in attrs.items():
            if key in HIDDEN_ATTRS or key == ATTR_UNIT_OF_MEASUREMENT or val is None:
                continue
            label = tr.get(f"{base}._.state_attributes.{key}.name") or key
            if isinstance(val, str):
                val = tr.get(f"{base}._.state_attributes.{key}.state.{val}") or val
            val = show(state.domain, key, val)  # as HA's own UI shows it: brightness as a percentage, ...
            shown.append(f"{label}={val if isinstance(val, str) else json.dumps(val, default=str)}")
        details = ", ".join(shown)
        if len(details) > DETAIL_LIMIT:
            details = details[:DETAIL_LIMIT] + "..."
        return (f"{name} is {value}" + (f" {unit}" if unit else "") + (f" ({details})" if details else "")
                + f", since {state.last_changed.isoformat(timespec='minutes')}.")
