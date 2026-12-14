"""Shared pieces for running System One Assist inside a real Home Assistant (tests/ha_smoke.py, tests/dev_ha.py).

  * FakeLLM: an OpenAI-compatible server. Values come back as schema-shaped defaults; replies echo
    the facts the integration passed in ("REPLY<<...>>"), so the reply shows exactly what happened.
  * FakeDecisionModel: a decision-model server that answers like a perfect model. Each scripted request says what it
    means (which entities, which actions); every question the integration asks is answered from
    that, with full confidence on the right options. A question the script cannot answer, an
    option missing from a question, or an unexposed device offered as an option is recorded as a
    problem, so a failure always points at the integration, not at the model.
  * boot_hass / setup_home: a Home Assistant with the `demo` integration, the System One Assist
    integration symlinked in, demo entities exposed to Assist and given areas from their names.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from custom_components.systemone_assist.pipeline import PROBE_STATE  # noqa: E402
from custom_components.systemone_assist.catalog import (  # noqa: E402
    CANNOT, CATEGORY, CHECK_STATE, CONVERSATION, DEVICE_SPECIALS, INSTR, INSTR_FOR, NO_SETTINGS, NONE_OF_THESE,
    NOT_SPECIFIED, NOT_SURE, SPECIAL_CATEGORIES, UNCLEAR, WHOLE_HOME, WRONG_DEVICE, make_state)

# Areas for the demo entities, from words in their name or entity id (first match wins).
AREA_WORDS = [("kitchen", "Kitchen"), ("living room", "Living Room"), ("ceiling", "Living Room"),
              ("bed", "Bedroom"), ("office", "Office"), ("garage", "Garage"), ("front door", "Entryway"),
              ("hallway", "Hallway"), ("walkman", "Kitchen"), ("hvac", "Hallway"), ("ecobee", "Bedroom")]
# Demo entities kept hidden from Assist, to check that unexposed devices are never offered.
UNEXPOSED = {"switch.decorative_lights"}


async def start_app(app: web.Application, port: int) -> web.AppRunner:
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


# ---------------------------------------------------------------------------------------- LLM

def fake_value(schema: dict) -> Any:
    t = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if t in ("integer", "number"):
        v = 40 if t == "integer" else 68
        v = max(schema.get("minimum", v), min(schema.get("maximum", v), v))
        return int(v) if t == "integer" else v
    if t == "array":
        return [128, 0, 255]
    if t == "string":
        return "jazz"
    if t == "object":
        return {k: fake_value(v) for k, v in schema.get("properties", {}).items()}
    return None


class FakeLLM:
    def __init__(self) -> None:
        self.fail: int | None = None       # HTTP status to answer with instead (simulates an outage)
        self.replies: list[str] = []       # the user message of every reply request
        self.extracts: list[dict] = []     # every value-extraction request
        self.values: dict[str, Any] = {}   # field key -> the value to answer (else a schema-shaped default)
        self.values_by_request: dict[str, dict[str, Any]] = {}  # request text -> its values (tests/dev_ha.py)

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/v1/{tail:.*}", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        if self.fail:
            return web.Response(status=self.fail, text="fake LLM outage")
        if request.path == "/v1/models":
            return web.json_response({"data": [{"id": "fake"}]})
        body = await request.json()
        if body.get("response_format"):
            self.extracts.append(body)
            schema = body["response_format"]["json_schema"]["schema"]
            values = {**self.values, **self.values_by_request.get(body["messages"][-1]["content"].strip(), {})}
            answer = {k: values[k] if k in values else fake_value(v)
                      for k, v in (schema.get("properties") or {}).items()}
            content = json.dumps(answer)
        else:
            last = body["messages"][-1]["content"]
            self.replies.append(last)
            content = "REPLY<<" + last.replace("\n", " ")[:600] + ">>"
        return web.json_response({"choices": [{"message": {"role": "assistant", "content": content}}]})


# --------------------------------------------------------------------------------------- decision model

@dataclass
class Script:
    """What one request means, for FakeDecisionModel.

    intent:  {entity_id: action | [actions]}; an action is an HA service ("light.turn_on"), a
             (service, [field keys]) pair for the optional settings the request gives, or "check"
             (check its state).
    values:  {field key: value} the fake LLM answers for those settings.
    kind:    "conversation" / "cannot" / "unclear" instead of devices.
    area:    {category: [areas]} answers that category's area question with these areas.
    device:  "not_sure" answers every device question with NOT_SURE.
    action:  "wrong_device" answers every action question with WRONG_DEVICE (needs pipeline.ACTION_BAILOUT).
    """

    intent: dict[str, Any] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    kind: str | None = None
    area: Any = None
    device: str | None = None
    action: str | None = None


def _onehot(criteria: list[str], picked: list[str]) -> dict[str, float]:
    picked = [p for p in picked if p in criteria]
    if not picked:  # nothing scripted is on offer (already recorded as a problem): answer evenly
        return {c: 1.0 / len(criteria) for c in criteria}
    return {c: (1.0 / len(picked) if c in picked else 0.0) for c in criteria}


def _answer(probs: dict[str, float]) -> dict:
    return {"probabilities": probs, "choice": max(probs, key=probs.get)}


class FakeDecisionModel:
    """A decision-model server that answers scripted requests correctly. Scripts are keyed by the full
    state ("Request: ...", plus "The user is in the X." when a satellite heard it)."""

    def __init__(self, model: str = "ha-assist") -> None:
        self.model = model
        self.scripts: dict[str, Script] = {}
        self.devices: dict[str, dict] = {}     # label -> {"entity_id", "cat", "area", "actions"} (exposed devices)
        self.hidden: set[str] = set()          # labels of devices that must never be offered
        self.fail: int | None = None
        self.log: list[tuple[str, dict, dict]] = []   # (state, question, answer)
        self.problems: list[str] = []
        self.states: list[str] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/systemone", self.systemone)
        return app

    def reset(self) -> None:
        self.log.clear()
        self.problems.clear()
        self.states.clear()
        self.fail = None

    async def systemone(self, request: web.Request) -> web.Response:
        if self.fail:
            return web.Response(status=self.fail, text="fake decision model failure")
        body = await request.json()
        if body["state"] == PROBE_STATE:  # the config flow's test question
            if body.get("model") != self.model:
                return web.Response(status=404, text=f"unknown model {body.get('model')!r}")
            crit = body["questions"]["q"]["criteria"]
            return web.json_response({"answers": {"q": _answer({c: 1.0 / len(crit) for c in crit})}})
        if body.get("model") != self.model:
            self.problems.append(f"request for model {body.get('model')!r}, expected {self.model!r}")
        state = body["state"]
        if not self.states or self.states[-1] != state:
            self.states.append(state)
        answers = {}
        for key, q in body["questions"].items():
            answers[key] = self.answer(state, q)
            self.log.append((state, q, answers[key]))
        return web.json_response({"answers": answers})

    # -- answering ---------------------------------------------------------------------------

    def _problem(self, msg: str) -> None:
        self.problems.append(msg)

    def _targets(self, script: Script) -> dict[str, dict]:
        """entity_id -> {"label", "cat", "area", "actions": {action name: [field names]}}."""
        by_entity = {d["entity_id"]: (label, d) for label, d in self.devices.items()}
        out = {}
        for eid, spec in script.intent.items():
            if eid not in by_entity:
                self._problem(f"scripted entity {eid} is not an exposed device")
                continue
            label, d = by_entity[eid]
            specs = spec if isinstance(spec, list) else [spec]
            actions: dict[str, list[str]] = {}
            for one in specs:
                service, keys = (one, []) if isinstance(one, str) else one
                if service == "check":
                    actions[CHECK_STATE] = []
                    continue
                offered = d["actions"].get(service)
                if offered is None:
                    self._problem(f"{eid} does not offer {service} (offers {sorted(d['actions'])})")
                    continue
                name, fields = offered
                missing = [k for k in keys if k not in fields]
                if missing:
                    self._problem(f"{service} on {eid} does not offer fields {missing} (offers {sorted(fields)})")
                actions[name] = [fields[k] for k in keys if k in fields]
            out[eid] = {"label": label, "cat": d["cat"], "area": d["area"], "actions": actions}
        return out

    def answer(self, state: str, q: dict) -> dict:
        instr, crit = q["instructions"], q.get("criteria") or []
        for c in crit:
            if c in self.hidden:
                self._problem(f"unexposed device offered: {c!r}")
        script = self.scripts.get(state)
        if script is None:
            self._problem(f"no script for state {state!r}")
            script = Script(kind="cannot")
        targets = self._targets(script)

        if instr == INSTR["category"]:
            if script.kind:
                picked = {"conversation": [CONVERSATION], "cannot": [CANNOT], "unclear": [UNCLEAR]}[script.kind]
            else:
                picked = sorted({t["cat"] for t in targets.values()})
            missing = [p for p in picked if p not in crit]
            if missing:
                self._problem(f"category question lacks {missing}")
            return _answer(_onehot(crit, picked))

        if instr.startswith(INSTR_FOR["area"].split("{")[0]):
            about = instr[len(INSTR_FOR["area"].split("{")[0]):].rstrip("?")
            cat = UNCLEAR if about == "any devices" else about.removeprefix("the ")
            if isinstance(script.area, dict) and cat in script.area:
                picked = script.area[cat]
            else:
                picked = sorted({t["area"] for t in targets.values()
                                 if (cat == UNCLEAR or t["cat"] == cat) and t["area"]}) or [NOT_SPECIFIED]
            return _answer(_onehot(crit, picked))

        if instr == INSTR["device"]:
            if script.device == "not_sure":
                return _answer(_onehot(crit, [NOT_SURE]))
            picked = [t["label"] for t in targets.values() if t["label"] in crit]
            return _answer(_onehot(crit, picked or [NONE_OF_THESE]))

        if instr.startswith("Does the request refer to the "):
            label = instr.removeprefix("Does the request refer to the ").rstrip("?")
            return {"noul": 1.0 if any(t["label"] == label for t in targets.values()) else 0.0}

        if instr.startswith("What should be done to the "):
            about = instr.removeprefix("What should be done to the ").rstrip("?")
            if script.action == "wrong_device":
                if WRONG_DEVICE not in crit:
                    self._problem(f"action question for {about!r} does not offer {WRONG_DEVICE!r} (offered {crit})")
                return _answer(_onehot(crit, [WRONG_DEVICE]))
            named = [t for t in targets.values() if t["label"] in about]
            if not named:
                self._problem(f"action question about {about!r}, which the script does not target")
                return _answer({c: 1.0 / len(crit) for c in crit})
            picked = list(dict.fromkeys(a for t in named for a in t["actions"]))
            missing = [a for a in picked if a not in crit]
            if missing:
                self._problem(f"action question for {about!r} lacks {missing} (offered {crit})")
            return _answer(_onehot(crit, picked))

        prefix, rest = INSTR_FOR["fields"].split("{action}")
        between = rest.split("{label}")[0]
        if instr.startswith(prefix):
            action, _, about = instr.removeprefix(prefix).rstrip("?").partition(between)
            named = [t for t in targets.values() if t["label"] in about and action in t["actions"]]
            if not named:
                self._problem(f"settings question for {action!r} on {about!r}, which the script does not target")
                return _answer(_onehot(crit, [NO_SETTINGS]))
            picked = list(dict.fromkeys(f for t in named for f in t["actions"][action]))
            missing = [f for f in picked if f not in crit]
            if missing:
                self._problem(f"settings question for {action!r} lacks {missing} (offered {crit})")
            return _answer(_onehot(crit, picked or [NO_SETTINGS]))

        self._problem(f"unexpected question {instr!r}")
        if q.get("type") == "noul":
            return {"noul": 0.0}
        return _answer({c: 1.0 / len(crit) for c in crit} if crit else {"?": 1.0})


# ---------------------------------------------------------------------------------------- HA

CONFIG_YAML = """homeassistant:
  name: {name}
  unit_system: us_customary
  time_zone: America/New_York
  latitude: 40.7
  longitude: -74.0
  elevation: 10
{extra}conversation:
demo:
logger:
  default: warning
  logs:
    custom_components.systemone_assist: debug
"""


def write_config(cfg: pathlib.Path, name: str, extra: str = "") -> None:
    (cfg / "custom_components").mkdir(parents=True, exist_ok=True)
    link = cfg / "custom_components" / "systemone_assist"
    if not link.exists():
        link.symlink_to(ROOT / "custom_components" / "systemone_assist")
    (cfg / "configuration.yaml").write_text(CONFIG_YAML.format(name=name, extra=extra))


async def boot_hass(cfg: pathlib.Path):
    from homeassistant import bootstrap
    from homeassistant.runner import RuntimeConfig

    hass = await bootstrap.async_setup_hass(RuntimeConfig(config_dir=str(cfg), skip_pip=True))
    if hass is None:
        raise RuntimeError("Home Assistant failed to set up (see the log above)")
    try:
        await asyncio.wait_for(hass.async_start(), 90)
    except TimeoutError:
        print("(HA start did not finish in 90 s; continuing)")
    await hass.async_block_till_done()
    return hass


def setup_home(hass) -> None:
    """Expose the demo devices to Assist (except UNEXPOSED) and give them areas from their names."""
    from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
    from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

    areas, ents, devs = ar.async_get(hass), er.async_get(hass), dr.async_get(hass)
    for st in hass.states.async_all():
        if st.domain not in CATEGORY:
            continue
        async_expose_entity(hass, "conversation", st.entity_id, st.entity_id not in UNEXPOSED)
        name = (st.name or "").lower() + " " + st.entity_id
        area = next((a for w, a in AREA_WORDS if w in name), None)
        entry = ents.async_get(st.entity_id)
        if area and entry:
            area_entry = areas.async_get_area_by_name(area) or areas.async_create(area)
            try:
                ents.async_update_entity(st.entity_id, area_id=area_entry.id)
            except ValueError:  # an entity without its own name: the area goes on its device
                devs.async_update_device(entry.device_id, area_id=area_entry.id)
    ents.async_update_entity("light.kitchen_lights", aliases={"cooking light"})   # an HA alias (aliases.py)


async def home_devices(hass, agent_id: str | None = None, device_id: str | None = None):
    """(devices, user_area) exactly as the integration sees them."""
    from homeassistant.components import conversation
    from homeassistant.core import Context

    from custom_components.systemone_assist.conversation import build_home

    return await build_home(hass, conversation.ConversationInput(
        text="", context=Context(), conversation_id=None, device_id=device_id, satellite_id=None,
        language="en", agent_id=agent_id or "conversation.systemone_assist"))


async def teach_fake_model(decider: FakeDecisionModel, hass) -> None:
    """Give FakeDecisionModel the exposed devices (by label, with their HA actions and fields) and the labels
    of the hidden ones."""
    from custom_components.systemone_assist.catalog import device_label

    devices, _ = await home_devices(hass)
    decider.devices = {d.label: {"entity_id": d.entity_id, "cat": d.cat, "area": d.area,
                              "actions": {a.service: (a.name, {f.key: f.name for f in a.optional})
                                          for a in d.actions}}
                    for d in devices}
    exposed = {d.entity_id for d in devices}
    areas = {d.area for d in devices if d.area}
    decider.hidden = set()
    for eid in UNEXPOSED:  # any label the hidden device could appear under
        st = hass.states.get(eid)
        if st and eid not in exposed:
            decider.hidden |= {st.name} | {device_label(st.name, a) for a in areas}


def satellite_device(hass, area: str) -> str | None:
    """A device in `area`, passed as device_id to simulate a voice satellite in that room."""
    from homeassistant.helpers import area_registry as ar, device_registry as dr

    a = ar.async_get(hass).async_get_area_by_name(area)
    if a is None:
        return None
    return next((d.id for d in dr.async_entries_for_area(dr.async_get(hass), a.id)), None)


def state_for(text: str, area: str | None) -> str:
    return make_state(text, area)


__all__ = ["FakeLLM", "FakeDecisionModel", "Script", "boot_hass", "setup_home", "write_config", "home_devices",
           "teach_fake_model", "satellite_device", "state_for", "start_app", "SPECIAL_CATEGORIES",
           "DEVICE_SPECIALS", "WHOLE_HOME"]
