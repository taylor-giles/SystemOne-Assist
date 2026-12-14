"""A local Home Assistant for trying System One Assist by hand, in the browser.

Runs the HA in .venv-ha with the `demo` integration (lights, covers, media players, ...; exposed
to Assist and given areas the same way as tests/ha_smoke.py) and the integration symlinked in,
so code changes apply on restart. It also starts:
  * a fake LLM on :8096 that echoes the facts it was given ("REPLY<<...>>"), so every reply
    shows exactly what the integration did. For the scripted requests it gives the values the
    script intends ("purple"); for anything else, placeholders (the first choice, a fixed number);
  * a fake decision model on :8095 that answers the requests scripted in tests/ha_smoke.py perfectly
    (anything else is answered "cannot handle this request", and the terminal says so).
To use the real model instead, enter http://127.0.0.1:8011 as the decision-model server in the
integration's settings (start that server yourself).

State (user account, config entry, settings) persists in .dev-ha/ in the repo; delete it to
start over. Ctrl-C stops everything.

Usage (repo root):
  . tests/env.sh; .venv-ha/bin/python tests/dev_ha.py [--host 127.0.0.1] [--port 8123] [--records bench/smoke-records.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import shutil
import signal
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from harness import (ROOT, FakeDecisionModel, FakeLLM, boot_hass, setup_home, start_app, state_for,  # noqa: E402
                     teach_fake_model, write_config)

LLM_PORT, MODEL_PORT = 8096, 8095


class LoudFakeDecisionModel(FakeDecisionModel):
    """Prints each request it sees, and any request it has no script for."""

    def answer(self, state, q):
        before = len(self.problems)
        out = super().answer(state, q)
        for p in self.problems[before:]:
            print(f"[fake decision model] {p}", flush=True)
        return out

    _last = None

    async def systemone(self, request):
        state = (await request.json()).get("state")
        if state != self._last:  # one line per request, not per question
            self._last = state
            print(f"[fake decision model] request: {state!r}", flush=True)
        return await super().systemone(request)


async def main(args) -> None:
    from ha_smoke import CASES

    llm, decider = FakeLLM(), LoudFakeDecisionModel()
    for case in CASES:  # the browser's Assist dialog has no satellite, so only those cases apply
        if not case.satellite and not case.model_fail and not case.llm_fail:
            decider.scripts.setdefault(state_for(case.text, None), case.script)
            llm.values_by_request.setdefault(case.text, case.script.values)
    runners = [await start_app(llm.app(), LLM_PORT), await start_app(decider.app(), MODEL_PORT)]

    cfg = ROOT / ".dev-ha"
    cfg.mkdir(exist_ok=True)
    write_config(cfg, "System One Dev", extra=(
        "frontend:\nassist_pipeline:\nhistory:\nlogbook:\n"
        f"http:\n  server_host: {args.host}\n  server_port: {args.port}\n"))
    if args.records:   # the smoke run's requests become the panel's history
        records = json.loads(pathlib.Path(args.records).read_text())
        (cfg / ".storage").mkdir(exist_ok=True)
        (cfg / ".storage" / "systemone_assist.history").write_text(json.dumps(
            {"version": 1, "minor_version": 1, "key": "systemone_assist.history", "data": {"records": records}}))
        print(f"Loaded {len(records)} request records from {args.records} into the panel's history.", flush=True)
    if args.benchmark:   # a tests/eval_http.py --records file, for the panel's Benchmark tab
        shutil.copy(args.benchmark, cfg / "systemone_assist_benchmark.json")
        print(f"Copied {args.benchmark} to the dev config as systemone_assist_benchmark.json.", flush=True)
    hass = await boot_hass(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    hass.bus.async_listen_once("homeassistant_stop", lambda _ev: stop.set())
    try:
        setup_home(hass)
        await hass.async_block_till_done()
        await teach_fake_model(decider, hass)
        if not hass.config_entries.async_entries("systemone_assist"):   # set it up against the fakes
            flow = await hass.config_entries.flow.async_init("systemone_assist", context={"source": "user"})
            res = await hass.config_entries.flow.async_configure(flow["flow_id"], {
                "decision_urls": f"http://127.0.0.1:{MODEL_PORT}", "decision_model": "ha-assist",
                "llm_urls": f"http://127.0.0.1:{LLM_PORT}"})
            print(f"Set up System One Assist against the fake servers: {res['type']} {res.get('errors') or ''}", flush=True)
            await hass.async_block_till_done()
        scripted = "\n".join(f"    {s.removeprefix('Request: ')}" for s in decider.scripts)
        print(f"""
================================================================================
Home Assistant: http://{args.host}:{args.port}
  First visit: create a user (onboarding). Then:
  1. (Done for you on first start.) Settings > Devices & services > Add integration > System One Assist
       Decision servers: http://127.0.0.1:{MODEL_PORT}   (fake)  or  http://127.0.0.1:8011  (real model)
       Decision model:   ha-assist
       LLM servers:   http://127.0.0.1:{LLM_PORT}   (fake; echoes what happened)
  2. Settings > Voice assistants > Add assistant, conversation agent: System One Assist
  3. Open Assist (the speech-bubble icon, or press 'a') and type a request.
  Per-request detail: Settings > Voice assistants > (assistant) > ... > Debug.
Requests the fake decision model knows:
{scripted}
Ctrl-C to stop.
================================================================================
""", flush=True)
        await stop.wait()
    finally:
        await hass.async_stop()
        for r in runners:
            await r.cleanup()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--host", default="127.0.0.1", help="address to serve the UI on (0.0.0.0 for the LAN)")
    p.add_argument("--port", type=int, default=8123)
    p.add_argument("--records", help="replace the panel's request history with these records (a ha_smoke.py run's "
                   "bench/smoke-records.json); the integration must be set up in this instance")
    p.add_argument("--benchmark", help="show this benchmark file (tests/eval_http.py --records) in the panel's Benchmark tab")
    asyncio.run(main(p.parse_args()))
