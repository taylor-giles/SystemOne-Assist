"""The System One sidebar panel: every request's questions, answers and timings, and a box to send one.

The panel is a custom web component (panel/systemone-panel.js, no build step) served from this
integration. It talks to Home Assistant over websocket commands, which need an admin user:

  systemone_assist/info       the conversation agents and the areas a request can come from
  systemone_assist/history    the recent requests' records, newest first
  systemone_assist/subscribe  each finished request's record, as it is recorded
  systemone_assist/ask        run a request through the agent (it acts for real) and return its record
  systemone_assist/benchmark  the last benchmark run, from systemone_assist_benchmark.json in the config folder
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import conversation, frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .history import History
from .record import EVENT

_LOGGER = logging.getLogger(__name__)

PANEL_PATH = "systemone-assist"
ELEMENT = "systemone-assist-panel"
STATIC_URL = "/systemone_assist_static"
MODULE = "systemone-panel.js"
FRONTEND_DIR = Path(__file__).parent / "panel"


async def async_setup_panel(hass: HomeAssistant) -> None:
    """Load the history, register the websocket commands (once per run) and add the sidebar panel."""
    data = hass.data.setdefault(DOMAIN, {})
    if "history" not in data:
        history = History(hass)
        await history.async_load()
        data["history"] = history
        for command in (ws_info, ws_history, ws_subscribe, ws_ask, ws_benchmark):
            websocket_api.async_register_command(hass, command)
    if not data.get("static"):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(FRONTEND_DIR), cache_headers=False)])
        data["static"] = True
    version = int((FRONTEND_DIR / MODULE).stat().st_mtime)  # a new file is fetched, not served from cache
    try:
        await panel_custom.async_register_panel(
            hass, frontend_url_path=PANEL_PATH, webcomponent_name=ELEMENT, sidebar_title="System One",
            sidebar_icon="mdi:graph-outline", module_url=f"{STATIC_URL}/{MODULE}?v={version}",
            require_admin=True)
    except ValueError:   # still registered: a reload of the integration
        pass


@callback
def async_remove_panel(hass: HomeAssistant) -> None:
    frontend.async_remove_panel(hass, PANEL_PATH, warn_if_unknown=False)


def _history(hass: HomeAssistant) -> History:
    return hass.data[DOMAIN]["history"]


def _agents(hass: HomeAssistant) -> list[dict[str, str]]:
    registry = er.async_get(hass)
    out = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        entity_id = registry.async_get_entity_id("conversation", DOMAIN, entry.entry_id)
        if entry.state is ConfigEntryState.LOADED and entity_id:
            out.append({"entry_id": entry.entry_id, "entity_id": entity_id, "title": entry.title})
    return out


def _origin(hass: HomeAssistant, area_name: str) -> tuple[str | None, str | None]:
    """(satellite_id, device_id) that makes a request count as coming from `area_name`: a voice satellite
    in the area if there is one, else any device there (Home Assistant takes the area from its device)."""
    area = ar.async_get(hass).async_get_area_by_name(area_name)
    if area is None:
        raise ValueError(f"There is no area called {area_name!r}.")
    for entity in er.async_entries_for_area(er.async_get(hass), area.id):
        if entity.domain == "assist_satellite":
            return entity.entity_id, None
    devices = dr.async_entries_for_area(dr.async_get(hass), area.id)
    if devices:
        return None, devices[0].id
    raise ValueError(f"The {area_name} has no satellite or device to send the request from.")


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/info"})
@websocket_api.require_admin
@callback
def ws_info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    areas = sorted(a.name for a in ar.async_get(hass).async_list_areas())
    connection.send_result(msg["id"], {"agents": _agents(hass), "areas": areas})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/history"})
@websocket_api.require_admin
@callback
def ws_history(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    connection.send_result(msg["id"], {"records": _history(hass).newest_first()})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
@websocket_api.require_admin
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    @callback
    def forward(event) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], event.data))

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(EVENT, forward)
    connection.send_result(msg["id"])


BENCHMARK_FILE = "systemone_assist_benchmark.json"


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/benchmark"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_benchmark(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """The benchmark file written by tests/eval_http.py --records (none: the panel says how to make one)."""
    path = Path(hass.config.path(BENCHMARK_FILE))

    def load() -> dict | None:
        return json.loads(path.read_text()) if path.is_file() else None

    try:
        benchmark = await hass.async_add_executor_job(load)
    except (OSError, ValueError) as err:
        connection.send_error(msg["id"], "unreadable", f"{BENCHMARK_FILE}: {err}")
        return
    connection.send_result(msg["id"], {"benchmark": benchmark})


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/ask",
    vol.Required("text"): vol.All(str, vol.Length(min=1, max=2000)),
    vol.Optional("area"): vol.Any(str, None),
    vol.Optional("entry_id"): str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_ask(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    agents = [a for a in _agents(hass) if msg.get("entry_id") in (None, a["entry_id"])]
    if not agents:
        connection.send_error(msg["id"], "not_found", "No System One Assist agent is set up and loaded.")
        return
    try:
        satellite_id, device_id = _origin(hass, msg["area"]) if msg.get("area") else (None, None)
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_area", str(err))
        return
    context = connection.context(msg)
    try:
        result = await conversation.async_converse(
            hass, msg["text"], None, context, language=hass.config.language, agent_id=agents[0]["entity_id"],
            device_id=device_id, satellite_id=satellite_id)
    except Exception as err:  # noqa: BLE001 - shown in the panel, not raised into the websocket handler
        _LOGGER.exception("Panel request failed")
        connection.send_error(msg["id"], "failed", f"{type(err).__name__}: {err}")
        return
    speech = result.response.speech.get("plain", {}).get("speech", "")
    connection.send_result(msg["id"], {"record": _history(hass).by_context(context.id), "speech": speech})
