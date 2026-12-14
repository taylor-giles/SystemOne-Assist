"""Failover behavior of servers.ServerPool against local test servers.

Run: PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv-ha/bin/python -m pytest -q tests/test_servers.py
(stale plugins in .venv-ha break plugin autoload)
"""

import asyncio
import pathlib
import sys

import aiohttp
import pytest
from aiohttp import web

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from custom_components.systemone_assist.servers import RequestRejected, ServerError, ServerPool, parse_urls  # noqa: E402

DEAD = "http://127.0.0.1:9"


async def start(handler, port):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


def answer(name, status=200):
    async def handler(request):
        if status != 200:
            return web.Response(status=status, text=f"{name} says {status}")
        return web.json_response({"server": name})
    return handler


def test_parse_urls():
    assert parse_urls("http://a:1/\n http://b:2 ,http://a:1\n\n") == ["http://a:1", "http://b:2"]


def run(coro):
    return asyncio.run(coro)


def test_failover_order_and_cooldown():
    async def main():
        good = await start(answer("good"), 18101)
        try:
            async with aiohttp.ClientSession() as s:
                pool = ServerPool(s, [DEAD, "http://127.0.0.1:18101"], cooldown=60)
                url, data = await pool.post("/x", {})
                assert data == {"server": "good"} and url.endswith("18101")
                assert DEAD in pool._down_until  # the dead one is now cooling down...
                assert pool._order()[0].endswith("18101")  # ...so the next call starts with the good one
        finally:
            await good.cleanup()
    run(main())


def test_5xx_fails_over_but_4xx_does_not():
    async def main():
        bad = await start(answer("bad", 503), 18102)
        rej = await start(answer("rej", 422), 18103)
        good = await start(answer("good"), 18104)
        try:
            async with aiohttp.ClientSession() as s:
                pool = ServerPool(s, ["http://127.0.0.1:18102", "http://127.0.0.1:18104"])
                assert (await pool.post("/x", {}))[1] == {"server": "good"}
                pool = ServerPool(s, ["http://127.0.0.1:18103", "http://127.0.0.1:18104"])
                with pytest.raises(RequestRejected):
                    await pool.post("/x", {})
        finally:
            for r in (bad, rej, good):
                await r.cleanup()
    run(main())


def test_all_down_raises_with_errors():
    async def main():
        async with aiohttp.ClientSession() as s:
            pool = ServerPool(s, [DEAD, "http://127.0.0.1:10"])
            with pytest.raises(ServerError) as err:
                await pool.post("/x", {})
            assert len(err.value.errors) == 2
    run(main())


def test_pinned_prefers_last_server():
    async def main():
        a = await start(answer("a"), 18105)
        b = await start(answer("b"), 18106)
        try:
            async with aiohttp.ClientSession() as s:
                pool = ServerPool(s, ["http://127.0.0.1:18105", "http://127.0.0.1:18106"])
                pinned = pool.pinned()
                pinned.url = "http://127.0.0.1:18106"  # as if b answered the first call of this request
                assert (await pinned.post("/x", {})) == {"server": "b"}
        finally:
            await a.cleanup()
            await b.cleanup()
    run(main())
