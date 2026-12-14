"""Ordered failover across a list of HTTP servers (no Home Assistant imports).

Each call tries the servers in the configured order, skipping any that failed within the last
`cooldown` seconds (unless every server is cooling down, in which case all are tried again).
Connection errors, timeouts and 5xx responses move on to the next server; a 4xx means the
request itself is wrong, so it is raised at once without trying the others.

`ServerPool.pinned()` returns a view that tries the server which last answered first, so the
several decision-model calls of one request stay on one server (and one model) whenever possible.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)


class ServerError(Exception):
    """A request failed on every server, or was rejected (4xx) by one."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class RequestRejected(ServerError):
    """A server answered 4xx: the request itself is wrong, so other servers are not tried."""


def parse_urls(text: str | list[str]) -> list[str]:
    """Server list from config text: one URL per line or comma-separated; trailing / removed."""
    items = text if isinstance(text, list) else text.replace(",", "\n").splitlines()
    urls = []
    for item in items:
        url = item.strip().rstrip("/")
        if url and url not in urls:
            urls.append(url)
    return urls


@dataclass
class ServerPool:
    """Failover across `urls`, in order."""

    session: aiohttp.ClientSession
    urls: list[str]
    api_key: str | None = None
    connect_timeout: float = 2.0
    timeout: float = 30.0
    cooldown: float = 60.0
    name: str = "server"
    _down_until: dict[str, float] = field(default_factory=dict)

    def _order(self, preferred: str | None = None) -> list[str]:
        now = time.monotonic()
        up = [u for u in self.urls if self._down_until.get(u, 0) <= now]
        down = [u for u in self.urls if u not in up]
        order = up + down  # cooling-down servers are the last resort, not skipped entirely
        if preferred in order:
            order.remove(preferred)
            order.insert(0, preferred)
        return order

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    async def request(self, method: str, path: str, payload: Any = None, *,
                      preferred: str | None = None, timeout: float | None = None) -> tuple[str, Any]:
        """(url that answered, decoded JSON). Raises ServerError when no server answered."""
        errors = []
        client_timeout = aiohttp.ClientTimeout(total=timeout or self.timeout, sock_connect=self.connect_timeout)
        for url in self._order(preferred):
            try:
                async with self.session.request(method, url + path, json=payload, headers=self._headers(),
                                                timeout=client_timeout) as resp:
                    if resp.status >= 500:
                        raise aiohttp.ClientResponseError(resp.request_info, resp.history, status=resp.status,
                                                          message=(await resp.text())[:200])
                    if resp.status >= 400:
                        raise RequestRejected(f"{self.name} {url} rejected the request: {resp.status} "
                                              f"{(await resp.text())[:300]}")
                    data = await resp.json(content_type=None)
                self._down_until.pop(url, None)
                return url, data
            except RequestRejected:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
                errors.append(f"{url}: {type(err).__name__}: {err}")
                self._down_until[url] = time.monotonic() + self.cooldown
                _LOGGER.warning("%s %s failed (%s), trying the next one", self.name, url, err)
        raise ServerError(f"no {self.name} answered ({len(self.urls)} configured)", errors)

    async def post(self, path: str, payload: Any, **kw) -> tuple[str, Any]:
        return await self.request("POST", path, payload, **kw)

    async def get(self, path: str, **kw) -> tuple[str, Any]:
        return await self.request("GET", path, **kw)

    def pinned(self) -> "PinnedPool":
        return PinnedPool(self)

    async def probe(self, path: str) -> dict[str, str | None]:
        """{url: None if it answered, else the error} for every server (used by the config flow)."""
        out = {}
        for url in self.urls:
            try:
                async with self.session.get(url + path, headers=self._headers(),
                                            timeout=aiohttp.ClientTimeout(total=5, sock_connect=self.connect_timeout)) as resp:
                    out[url] = None if resp.status < 400 else f"HTTP {resp.status}"
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                out[url] = f"{type(err).__name__}: {err}"
        return out


@dataclass
class PinnedPool:
    """A per-request view of a pool that keeps using whichever server answered last."""

    pool: ServerPool
    url: str | None = None

    async def post(self, path: str, payload: Any, **kw) -> Any:
        self.url, data = await self.pool.post(path, payload, preferred=self.url, **kw)
        return data
