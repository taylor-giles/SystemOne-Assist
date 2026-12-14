"""The last requests' step-by-step records, kept across restarts for the System One panel.

conversation.py hands every finished request's record (record.py) to `History.add`, which stamps it with
an id and a time. The panel (panel.py) lists them and shows each one's questions, answers and timings.
"""

from __future__ import annotations

import uuid
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

MAX_RECORDS = 100
SAVE_DELAY = 5  # seconds: one write per burst of requests


class History:
    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.history")
        self.records: list[dict[str, Any]] = []   # oldest first

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self.records = list((data or {}).get("records", []))[-MAX_RECORDS:]

    def add(self, record: dict[str, Any], context_id: str) -> dict[str, Any]:
        """Stamp `record` with an id, a UTC time and its HA context id, and keep it."""
        record["id"] = uuid.uuid4().hex
        record["time"] = dt_util.utcnow().isoformat()
        record["context_id"] = context_id
        self.records.append(record)
        del self.records[:-MAX_RECORDS]
        self._store.async_delay_save(self._data, SAVE_DELAY)
        return record

    def newest_first(self, limit: int = MAX_RECORDS) -> list[dict[str, Any]]:
        return self.records[::-1][:limit]

    def by_context(self, context_id: str) -> dict[str, Any] | None:
        return next((r for r in reversed(self.records) if r.get("context_id") == context_id), None)

    def _data(self) -> dict[str, Any]:
        return {"records": self.records}
