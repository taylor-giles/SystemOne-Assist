# Tests

Run everything from the repository root.

## Setup

A virtualenv named `.venv-ha` with Python 3.14 and:

- `homeassistant==2026.12.1` (the version the integration targets)
- `pytest`
- `pymicro-vad` and `pyspeex-noise` (only needed for the Assist dialog in `dev_ha.py`; they have no
  wheels for 3.14, so they must be built, which needs a C compiler)

On NixOS, `. tests/env.sh` first, so the wheels find libstdc++ and zlib. Elsewhere it does nothing.

## Unit tests (no Home Assistant needed to run the logic)

    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv-ha/bin/python -m pytest -q tests/test_servers.py tests/test_request.py tests/test_display.py tests/test_history.py

Failover behaviour of the server pool, and the decision-model request body with its extra-parameters
setting, the conversation-history length, and the attribute units and conversions (`display.py`), which are checked against the tables in
the installed Home Assistant frontend. Plugin autoload is disabled because stale pytest plugins in the venv can break it.

## Integration suite

    . tests/env.sh; .venv-ha/bin/python tests/ha_smoke.py [-k TEXT] [-v] [--real-model]

Boots a real Home Assistant with the `demo` integration, checks the config flow's error handling,
then sends requests through HA's conversation API. A fake decision model (`harness.py`) answers each
case from its script like a perfect model, so any failure is an integration bug. Each case checks the
exact service calls, the facts given to the reply LLM, and the state sent to the decision model.
Uses ports 8099 (LLM), 8098 (decision model) and 18123 (Home Assistant). The exit status is 0 when
everything passes.

`--real-model` sends the questions to a real decision-model server on port 8011 instead (start it
yourself). That checks the model's answers, not the integration, and skips the failure cases.

## Trying the integration by hand

    . tests/env.sh; .venv-ha/bin/python tests/dev_ha.py [--host 127.0.0.1] [--port 8123]

A persistent Home Assistant at http://127.0.0.1:8123 with the same demo home, a fake LLM and a fake
decision model that knows the smoke cases. Its state is kept in `.dev-ha/` (gitignored); delete that
folder to start over.

## Viewing a smoke run in the panel

`ha_smoke.py` saves every request's record to `bench/smoke-records.json` (`--records FILE` to change it, an
empty value to skip). Start the dev instance with those records as the panel's history:

    . tests/env.sh; .venv-ha/bin/python tests/dev_ha.py --records bench/smoke-records.json

then open http://127.0.0.1:8123 and the "System One" sidebar entry. The integration has to be set up in the
dev instance first (see the steps `dev_ha.py` prints); `--records` replaces whatever history it had.

## Benchmark results in the panel

`tests/eval_http.py` (not committed; it needs the training data) can write its results as a file the panel's
Benchmark tab shows: an overview (whole requests correct, by source, where the failures went wrong, speed)
and every case with its questions, the expected and the chosen actions.

    .venv-ha/bin/python tests/eval_http.py http://127.0.0.1:8011 --data training/data/bench-ext.jsonl \
        --records bench/benchmark.json --name "my model"
    . tests/env.sh; .venv-ha/bin/python tests/dev_ha.py --benchmark bench/benchmark.json

In a real Home Assistant, put the file in the config folder as `systemone_assist_benchmark.json`.
