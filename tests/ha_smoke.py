"""End-to-end checks of the System One Assist integration inside a real Home Assistant.

Boots the HA in .venv-ha with the `demo` integration, sets System One Assist up through its real config
flow, and sends each case through HA's conversation API. For every case it checks:
  * the exact service calls made (by listening to HA's call_service events for the request's
    context): nothing missing, nothing extra, and the expected service data;
  * what the reply was built from (the facts handed to the LLM) or the spoken reply itself;
  * with the fake decision model (default): the state the decision model was sent (satellite room or not), that every
    question could be answered from the case's script, and that hidden devices were never offered.

The fake decision model answers like a perfect model (tests/harness.py), so a failure is an integration bug.
--real-model uses the server on :8011 instead (a model check; failure cases are skipped).

Usage (repo root):
  . tests/env.sh; .venv-ha/bin/python tests/ha_smoke.py [--real-model] [-k TEXT] [-v]
Exit status 0 when every check passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from harness import (FakeDecisionModel, FakeLLM, Script, boot_hass, satellite_device, setup_home,  # noqa: E402
                     start_app, state_for, teach_fake_model, write_config)
from custom_components.systemone_assist.catalog import NOT_SPECIFIED as NOT_SPECIFIED_LABEL  # noqa: E402
from custom_components.systemone_assist import pipeline  # noqa: E402
from custom_components.systemone_assist.record import EVENT, format_record  # noqa: E402

LLM_PORT, MODEL_PORT = 8099, 8098
DEAD = "http://127.0.0.1:9"     # always first: every request exercises failover
LLM_URL = f"http://127.0.0.1:{LLM_PORT}"
FAKE_MODEL_URLS = f"{DEAD}\nhttp://127.0.0.1:{MODEL_PORT}"
REAL_MODEL_URLS = f"{DEAD}\nhttp://127.0.0.1:8011"


@dataclass
class Case:
    text: str
    script: Script = field(default_factory=Script)
    satellite: str | None = None                  # area of the voice satellite that heard it
    calls: list[tuple] = field(default_factory=list)   # (service, entity_id[, exact data])
    facts: list[str] = field(default_factory=list)     # substrings of the facts given to the LLM
    speech: list[str] = field(default_factory=list)    # substrings of the final spoken reply
    model_fail: int | None = None                  # fake decision model answers with this HTTP status
    llm_fail: int | None = None                   # fake LLM answers with this HTTP status
    bailout: bool | None = None                   # force pipeline.ACTION_BAILOUT (the action question offers "wrong device"); None: its default
    sent: str | None = None                       # the request text the decision model should get when HA aliases rewrite it
    note: str = ""


# Scripts name HA services and the optional fields the request gives (see harness.Script);
# Script.values are what the fake LLM answers for those fields.
PURPLE = Script({"light.ceiling_lights": ("light.turn_on", ["color_name"]),
                 "light.living_room_rgbww_lights": ("light.turn_on", ["color_name"])}, values={"color_name": "purple"})

CASES = [
    # first: later cases change the demo devices
    Case("how bright is the kitchen light", Script({"light.kitchen_lights": "check"}),
         facts=["Kitchen Lights is On", "Brightness=71%"], note="brightness shown as the UI does"),
    Case("turn on the cooking light", Script({"light.kitchen_lights": "light.turn_on"}), sent="turn on the Kitchen Lights",
         calls=[("light.turn_on", "light.kitchen_lights", {})], note="HA alias of Kitchen Lights, rewritten before the model"),
    # --- single actions --------------------------------------------------------------------
    Case("turn on the kitchen lights", Script({"light.kitchen_lights": "light.turn_on"}),
         calls=[("light.turn_on", "light.kitchen_lights", {})], facts=["Did 'Turn on light' on Kitchen Lights."]),
    Case("unlock the kitchen door", Script({"lock.kitchen_door": "lock.unlock"}),
         calls=[("lock.unlock", "lock.kitchen_door")], note="optional code not given: not asked of the LLM"),
    Case("make the living room lights purple", PURPLE,
         calls=[("light.turn_on", "light.ceiling_lights", {"color_name": "purple"}),
                ("light.turn_on", "light.living_room_rgbww_lights", {"color_name": "purple"})]),
    Case("dim the office lights a lot",
         Script({"light.office_rgbw_lights": ("light.turn_on", ["brightness_step_pct"])},
                values={"brightness_step_pct": -40}),
         calls=[("light.turn_on", "light.office_rgbw_lights", {"brightness_step_pct": -40})]),
    Case("turn the volume down on the bedroom speaker a bit",
         Script({"media_player.bedroom": "media_player.volume_set"}, values={"volume_level": 0.95}),
         calls=[("media_player.volume_set", "media_player.bedroom", {"volume_level": 0.95})],
         note="required field: no settings question; the LLM sees the current volume"),
    Case("play some jazz on the living room speaker",
         Script({"media_player.living_room": "media_player.play_media"},
                values={"media": {"media_content_id": "jazz", "media_content_type": "music"}}),
         calls=[("media_player.play_media", "media_player.living_room",
                 {"media_content_id": "jazz", "media_content_type": "music"})],
         note="HA itself turns the 'media' field into media_content_id/type"),
    Case("set the thermostat to 68",
         Script({"climate.heatpump": ("climate.set_temperature", ["temperature"])}, values={"temperature": 68}),
         calls=[("climate.set_temperature", "climate.heatpump", {"temperature": 68})]),
    Case("switch the heat pump off",
         Script({"climate.heatpump": "climate.set_hvac_mode"}, values={"hvac_mode": "off"}),
         calls=[("climate.set_hvac_mode", "climate.heatpump", {"hvac_mode": "off"})],
         note="choices come from the device's hvac_modes"),
    Case("set the living room fan to 40 percent",
         Script({"fan.living_room_fan": "fan.set_percentage"}, values={"percentage": 40}),
         calls=[("fan.set_percentage", "fan.living_room_fan", {"percentage": 40})]),
    Case("turn on the bed light and make it blue",
         Script({"light.bed_light": ("light.turn_on", ["rgb_color"])}, values={"rgb_color": [0, 0, 255]}),
         calls=[("light.turn_on", "light.bed_light", {"rgb_color": [0, 0, 255]})],
         note="one action with a setting, one call"),

    # --- values HA's schema catches ----------------------------------------------------------
    Case("set the living room fan to 150 percent",
         Script({"fan.living_room_fan": "fan.set_percentage"}, values={"percentage": 150}),
         calls=[("fan.set_percentage", "fan.living_room_fan", {"percentage": 100})],
         note="out of range: clamped to HA's maximum"),
    Case("make the bed light purplish",
         Script({"light.bed_light": ("light.turn_on", ["color_name"])}, values={"color_name": "purplish"}),
         facts=["was unusable"], note="not one of HA's choices: nothing done"),

    # --- several parts -----------------------------------------------------------------------
    Case("close the garage door and turn off the kitchen lights",
         Script({"cover.garage_door": "cover.close_cover", "light.kitchen_lights": "light.turn_off"}),
         calls=[("cover.close_cover", "cover.garage_door"), ("light.turn_off", "light.kitchen_lights")]),
    Case("set the thermostat to 68 and turn off the living room lights",
         Script({"climate.heatpump": ("climate.set_temperature", ["temperature"]),
                 "light.ceiling_lights": "light.turn_off", "light.living_room_rgbww_lights": "light.turn_off"},
                values={"temperature": 68}),
         calls=[("climate.set_temperature", "climate.heatpump", {"temperature": 68}),
                ("light.turn_off", "light.ceiling_lights"), ("light.turn_off", "light.living_room_rgbww_lights")]),

    # --- where the user is -----------------------------------------------------------------
    Case("turn off the lights in here", Script({"light.kitchen_lights": "light.turn_off"}), satellite="Kitchen",
         calls=[("light.turn_off", "light.kitchen_lights")]),
    Case("turn off the lights in here", Script({"light.bed_light": "light.turn_off"}, area={"lights": [NOT_SPECIFIED_LABEL]}, device="not_sure"),
         facts=["unclear"], note="no satellite and no room named: ask, do nothing"),

    # --- no action ---------------------------------------------------------------------------
    Case("is the front door locked", Script({"lock.front_door": "check"}), facts=["Front Door is locked"]),
    Case("what's the weather like", Script({"weather.demo_weather_north": "check"}), facts=["Demo Weather North is", "Get weather forecasts"]),
    Case("tell me a joke", Script(kind="conversation"), facts=["tell me a joke"]),
    Case("order me a pizza", Script(kind="cannot"), facts=["not something this smart home can do"]),
    Case("turn off the lamp", Script({"light.bed_light": "light.turn_off"}, device="not_sure"),
         facts=["unclear which device"]),
    Case("turn off the lamp in the garage", Script({"light.bed_light": "light.turn_off"}, action="wrong_device"),
         facts=["unclear which device"], bailout=True,
         note="the decision model rejects the device it picked on the action question: nothing is done, the LLM asks"),

    # --- failures ----------------------------------------------------------------------------
    Case("turn on the kitchen lights", Script({"light.kitchen_lights": "light.turn_on"}), model_fail=500,
         speech=["decision model unreachable"], note="every decision-model server down: nothing done"),
    Case("turn on the kitchen lights", Script({"light.kitchen_lights": "light.turn_on"}), model_fail=400,
         speech=["decision model unreachable"], note="the decision model rejects the request (4xx)"),
    Case("turn on the kitchen lights", Script({"light.kitchen_lights": "light.turn_on"}), llm_fail=500,
         calls=[("light.turn_on", "light.kitchen_lights")], speech=["Did 'Turn on light' on Kitchen Lights"],
         note="LLM down: the action still happens; the facts are spoken"),
    Case("make the living room lights purple", PURPLE, llm_fail=500,
         speech=["Could not 'Turn on light'"], note="LLM down: a value cannot be worked out"),
]


# ------------------------------------------------------------------------------------ helpers

def _entities(data: dict) -> list[str]:
    eid = data.get("entity_id")
    return [eid] if isinstance(eid, str) else list(eid or [])


def check_calls(expected: list[tuple], actual: list[tuple[str, str, dict]]) -> list[str]:
    errs, left = [], list(actual)
    for exp in expected:
        service, eid, want = exp[0], exp[1], (exp[2] if len(exp) > 2 else {})
        match = next((a for a in left if a[0] == service and a[1] == eid
                      and (a[2] == want if len(exp) > 2 else True)), None)
        if match:
            left.remove(match)
        else:
            near = [a for a in left if a[1] == eid]
            errs.append(f"missing call {service} on {eid} with {want}" + (f" (got {near})" if near else ""))
    errs += [f"unexpected call {a[0]} on {a[1]} with {a[2]}" for a in left]
    return errs


async def config_flow_checks(hass, decision_urls: str) -> list[str]:
    """Bad input must be rejected with the right error; good input must create the entry."""
    out = []

    async def attempt(data: dict) -> dict:
        flow = await hass.config_entries.flow.async_init("systemone_assist", context={"source": "user"})
        return await hass.config_entries.flow.async_configure(flow["flow_id"], data)

    base = {"decision_urls": decision_urls, "decision_model": "ha-assist", "llm_urls": LLM_URL}
    for label, data, field_, err in [
        ("non-http decision-model URL", {**base, "decision_urls": "ftp://example"}, "decision_urls", "invalid_urls"),
        ("only a dead decision-model server", {**base, "decision_urls": DEAD}, "decision_urls", "decision_unreachable"),
        ("model not loaded", {**base, "decision_model": "no-such-model"}, "decision_urls", "decision_unreachable"),
        ("extra parameters are not JSON", {**base, "decision_params": "max_len=1"}, "decision_params", "invalid_params"),
        ("extra parameters are not an object", {**base, "decision_params": "[1]"}, "decision_params", "invalid_params"),
        ("only a dead LLM server", {**base, "llm_urls": DEAD}, "llm_urls", "llm_unreachable"),
    ]:
        res = await attempt(data)
        got = (res.get("errors") or {}).get(field_)
        ok = res["type"] == "form" and got == err
        out.append(("PASS" if ok else "FAIL") + f"  config flow: {label} -> {field_}={got}"
                   + ("" if ok else f" (expected {err}; result {res['type']})"))
        if res["type"] == "form":
            hass.config_entries.flow.async_abort(res["flow_id"])
    res = await attempt(base)
    ok = res["type"] == "create_entry"
    out.append(("PASS" if ok else "FAIL") + f"  config flow: valid settings -> {res['type']} {res.get('errors') or ''}")
    return out


# --------------------------------------------------------------------------------------- main

async def panel_checks(hass, decider, llm) -> list[str]:
    """The System One panel: its script is served, its websocket commands work for an admin and not for
    anyone else, and a request sent through `ask` comes back as a record that is also pushed to
    subscribers and kept in the history."""
    import asyncio
    from datetime import timedelta

    import aiohttp
    from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN

    out: list[str] = []

    def check(ok: bool, label: str, detail: str = "") -> None:
        out.append(("PASS" if ok else "FAIL") + f"  panel: {label}" + (f"\n      {detail}" if detail and not ok else ""))

    async def token_for(name: str, admin: bool) -> str:
        user = await hass.auth.async_create_user(name, group_ids=["system-admin" if admin else "system-users"])
        refresh = await hass.auth.async_create_refresh_token(
            user, client_name=name, token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
            access_token_expiration=timedelta(hours=1))
        return hass.auth.async_create_access_token(refresh)

    class Socket:
        def __init__(self, ws):
            self.ws, self.n, self.events = ws, 0, []

        async def call(self, **msg):
            self.n += 1
            await self.ws.send_json({"id": self.n, **msg})
            while True:
                reply = await asyncio.wait_for(self.ws.receive_json(), 30)
                if reply.get("id") == self.n and reply["type"] == "result":
                    return reply
                if reply["type"] == "event":
                    self.events.append(reply["event"])

        async def drain(self):
            try:
                while True:
                    reply = await asyncio.wait_for(self.ws.receive_json(), 0.5)
                    if reply["type"] == "event":
                        self.events.append(reply["event"])
            except TimeoutError:
                pass

    async def connect(session, token):
        ws = await session.ws_connect("http://127.0.0.1:18123/api/websocket")
        await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": token})
        if (await ws.receive_json())["type"] != "auth_ok":
            raise RuntimeError("websocket login failed")
        return Socket(ws)

    check("systemone-assist" in hass.data.get("frontend_panels", {}), "the sidebar panel is registered")
    async with aiohttp.ClientSession() as session:
        async with session.get("http://127.0.0.1:18123/systemone_assist_static/systemone-panel.js") as resp:
            body = await resp.text()
            check(resp.status == 200 and "customElements.define" in body, "the script is served", f"status {resp.status}")

        admin = await connect(session, await token_for("Panel admin", True))
        info = (await admin.call(type="systemone_assist/info"))["result"]
        check(len(info["agents"]) == 1 and "Kitchen" in info["areas"], "info lists the agent and the areas", str(info))
        before = (await admin.call(type="systemone_assist/history"))["result"]["records"]
        check(len(before) > 0 and all(k in before[0] for k in ("id", "time", "steps", "reply")),
              "history holds the earlier requests, newest first", f"{len(before)} records")
        check(all(a["time"] >= b["time"] for a, b in zip(before, before[1:])), "history is newest first")
        await admin.call(type="systemone_assist/subscribe")

        text = "turn off the kitchen lights"
        decider.reset()
        decider.scripts = {state_for(text, "Kitchen"): Script({"light.kitchen_lights": "light.turn_off"})}
        llm.replies.clear()
        llm.values = {}
        result = await admin.call(type="systemone_assist/ask", text=text, area="Kitchen")
        await admin.drain()
        record = (result.get("result") or {}).get("record")
        check(result.get("success") is True and record is not None, "ask runs a request", str(result)[:300])
        if record:
            check(record["plan"] == "actions" and record["satellite_area"] == "Kitchen" and record["request"] == text,
                  "ask: the request came from the chosen room and acted", f"{record['plan']} {record['satellite_area']}")
            check(any(e["kind"] == "decision" and "ms" in e and "answer" in e for e in record["steps"])
                  and any(e["kind"] == "service" for e in record["steps"]), "ask: the record has timed questions and the action")
            check([e["id"] for e in admin.events] == [record["id"]], "the finished request is pushed to subscribers",
                  f"{[e['id'] for e in admin.events]} vs {record['id']}")
            after = (await admin.call(type="systemone_assist/history"))["result"]["records"]
            check(after[0]["id"] == record["id"] and len(after) == len(before) + 1, "history now starts with it")
        bad = await admin.call(type="systemone_assist/ask", text="hello", area="Nowhere")
        check(bad.get("success") is False and bad["error"]["code"] == "invalid_area", "ask rejects an unknown area")
        await admin.ws.close()

        plain = await connect(session, await token_for("Panel user", False))
        denied = await plain.call(type="systemone_assist/history")
        check(denied.get("success") is False and denied["error"]["code"] == "unauthorized", "a non-admin user is refused",
              str(denied)[:200])
        await plain.ws.close()
    return out


async def main(args) -> int:
    from homeassistant.components import conversation
    from homeassistant.const import EVENT_CALL_SERVICE
    from homeassistant.core import Context
    from homeassistant.helpers import entity_registry as er

    llm, decider = FakeLLM(), FakeDecisionModel()
    runners = [await start_app(llm.app(), LLM_PORT)]
    if not args.real_model:
        runners.append(await start_app(decider.app(), MODEL_PORT))
    decision_urls = REAL_MODEL_URLS if args.real_model else FAKE_MODEL_URLS

    cfg = pathlib.Path(tempfile.mkdtemp(prefix="ha-smoke-"))
    write_config(cfg, "Smoke", extra="http:\n  server_host: 127.0.0.1\n  server_port: 18123\n")  # not 8123: dev_ha.py
    hass = await boot_hass(cfg)
    results: list[str] = []
    failed = 0
    try:
        setup_home(hass)
        await hass.async_block_till_done()
        await teach_fake_model(decider, hass)

        for line in await config_flow_checks(hass, decision_urls):
            results.append(line)
            failed += line.startswith("FAIL")
        await hass.async_block_till_done()
        agent = next((e.entity_id for e in er.async_get(hass).entities.values() if e.platform == "systemone_assist"), None)
        if agent is None:
            print("\n".join(results) + "\nFAIL  no System One Assist agent was created; stopping")
            return 1

        calls: list[tuple[str, Any]] = []
        hass.bus.async_listen(EVENT_CALL_SERVICE, lambda ev: calls.append((ev.context.id, ev.data)))
        records: list[tuple[str, dict]] = []
        hass.bus.async_listen(EVENT, lambda ev: records.append((ev.context.id, dict(ev.data))))

        cases = [c for c in CASES if not args.k or args.k.lower() in c.text.lower()]
        for case in cases:
            label = case.text + (f"   [satellite in {case.satellite}]" if case.satellite else "") + \
                (f"   [{case.note}]" if case.note else "")
            if args.real_model and (case.model_fail or case.llm_fail):
                results.append(f"SKIP  {label}")
                continue
            dev = satellite_device(hass, case.satellite) if case.satellite else None
            if case.satellite and dev is None:
                results.append(f"FAIL  {label}\n      no device in area {case.satellite} to act as the satellite")
                failed += 1
                continue
            state = state_for(case.sent or case.text, case.satellite)
            decider.reset()
            decider.scripts = {state: case.script}
            decider.fail, llm.fail = case.model_fail, case.llm_fail
            llm.replies.clear()
            llm.values = dict(case.script.values)
            calls.clear()
            records.clear()

            ctx = Context()
            crash = None
            bailout_default = pipeline.ACTION_BAILOUT
            if case.bailout is not None:
                pipeline.ACTION_BAILOUT = case.bailout
            try:
                res = await conversation.async_converse(hass, case.text, None, ctx, language="en", agent_id=agent,
                                                        device_id=dev)
                speech = res.response.speech.get("plain", {}).get("speech", "")
            except Exception as err:  # noqa: BLE001 - a crash is a failed case, not the end of the run
                crash, speech = f"conversation crashed: {type(err).__name__}: {err}", ""
            await hass.async_block_till_done()
            pipeline.ACTION_BAILOUT = bailout_default
            decider.fail = llm.fail = None
            mine = [(f"{d['domain']}.{d['service']}", e, {k: v for k, v in d.get("service_data", {}).items()
                                                         if k != "entity_id"})
                    for cid, d in calls if cid == ctx.id
                    for e in _entities(d.get("service_data", {}))
                    if (d["domain"], d["service"]) != ("weather", "get_forecasts")]

            errs = ([crash] if crash else []) + check_calls(case.calls, mine)
            facts = "\n".join(llm.replies)
            errs += [f"reply facts lack {s!r}" for s in case.facts if s.lower() not in facts.lower()]
            errs += [f"speech lacks {s!r}" for s in case.speech if s.lower() not in speech.lower()]
            mine_records = [r for cid, r in records if cid == ctx.id]
            if len(mine_records) != 1:
                errs.append(f"expected one {EVENT} event, got {len(mine_records)}")
            elif not crash:
                rec = mine_records[0]
                if case.sent and (rec["steps"][0]["kind"] != "rewrite" or rec["steps"][0]["rewritten"] != case.sent):
                    errs.append("the record's first step should be the alias rewrite")
                if case.sent and rec["state"] != state:
                    errs.append(f"the decision model got {rec['state']!r}, expected {state!r}")
                if rec["reply"] != speech:
                    errs.append(f"record reply {rec['reply'][:80]!r} differs from the speech")
                n_service = sum(1 for e in rec["steps"] if e["kind"] == "service" and e["service"] != "weather.get_forecasts")
                if n_service != len({(c[0], c[1]) for c in mine}):
                    errs.append(f"record has {n_service} service steps, HA saw {len(mine)} calls")
                if not args.real_model and not case.model_fail:
                    n_decisions = sum(1 for e in rec["steps"] if e["kind"] == "decision")
                    if n_decisions != len(decider.log):
                        errs.append(f"record has {n_decisions} decision steps, the fake decision model answered {len(decider.log)}")
            if not args.real_model:
                errs += [f"fake decision model: {p}" for p in dict.fromkeys(decider.problems)]
                if not case.model_fail and decider.states != [state]:
                    errs.append(f"the decision model was sent states {decider.states}, expected [{state!r}]")
            if errs:
                failed += 1
                results.append(f"FAIL  {label}\n" + "\n".join(f"      {e}" for e in errs)
                               + f"\n      speech: {speech[:300]}")
            else:
                results.append(f"PASS  {label}")
            if args.v and mine_records:
                results.append("\n".join("      " + line for line in format_record(mine_records[0]).splitlines()))
        if not args.k and not args.real_model:
            for line in await panel_checks(hass, decider, llm):
                results.append(line)
                failed += line.startswith("FAIL")
        history = hass.data.get("systemone_assist", {}).get("history")
        if history and args.records:   # the run's requests, to look at in the panel: dev_ha.py --records FILE
            path = pathlib.Path(args.records)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(history.records, indent=1, default=str))
            results.append(f"(saved {len(history.records)} request records to {path})")
    finally:
        await hass.async_stop()
        for r in runners:
            await r.cleanup()
        shutil.rmtree(cfg, ignore_errors=True)

    print("\n" + "\n".join(results))
    total = sum(1 for r in results if r[:4] in ("PASS", "FAIL"))
    print(f"\n{total - failed}/{total} passed" + (" (real model)" if args.real_model else " (fake decision model)"))
    return 1 if failed else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--real-model", action="store_true", help="use the server on :8011 instead of the fake")
    p.add_argument("-k", help="only run cases whose text contains this")
    p.add_argument("--records", default=str(pathlib.Path(__file__).resolve().parent.parent / "bench/smoke-records.json"),
                   help="save the run's request records here, to view in the panel (empty: do not save)")
    p.add_argument("-v", action="store_true", help="show every call, reply and decision-model question")
    sys.exit(asyncio.run(main(p.parse_args())))
