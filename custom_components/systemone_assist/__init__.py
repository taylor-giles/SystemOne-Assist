"""System One Assist: a conversation agent where a decision model makes every decision and an LLM
only writes the reply. Both are reached through ordered failover lists of servers."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (CONF_DECISION_API_KEY, CONF_DECISION_MODEL, CONF_DECISION_PARAMS, CONF_DECISION_URLS,
                    CONF_HISTORY_MESSAGES, CONF_LLM_API_KEY, CONF_LLM_MODEL, CONF_LLM_URLS, CONF_PROMPT, DEFAULT_DECISION_MODEL,
                    DEFAULT_DECISION_PARAMS, DEFAULT_HISTORY_MESSAGES, DEFAULT_PROMPT, DOMAIN)
from .llm import LLMClient
from .panel import async_remove_panel, async_setup_panel
from .pipeline import parse_params
from .servers import ServerPool, parse_urls

PLATFORMS = [Platform.CONVERSATION]


@dataclass
class AssistRuntime:
    decision: ServerPool
    decision_model: str
    decision_params: dict
    llm: LLMClient
    prompt: str
    history_messages: int


type AssistConfigEntry = ConfigEntry[AssistRuntime]


def settings(entry: ConfigEntry) -> dict:
    """Entry data overridden by options (the options flow edits the same fields)."""
    return {**entry.data, **entry.options}


async def async_setup_entry(hass: HomeAssistant, entry: AssistConfigEntry) -> bool:
    conf = settings(entry)
    session = async_get_clientsession(hass)
    decision_pool = ServerPool(session, parse_urls(conf[CONF_DECISION_URLS]),
                          api_key=conf.get(CONF_DECISION_API_KEY) or None, name="decision model server", timeout=20)
    llm_pool = ServerPool(session, parse_urls(conf[CONF_LLM_URLS]), api_key=conf.get(CONF_LLM_API_KEY) or None,
                          name="LLM server", timeout=60)
    entry.runtime_data = AssistRuntime(
        decision=decision_pool, decision_model=conf.get(CONF_DECISION_MODEL) or DEFAULT_DECISION_MODEL,
        decision_params=parse_params(conf.get(CONF_DECISION_PARAMS, DEFAULT_DECISION_PARAMS)),
        llm=LLMClient(llm_pool, conf.get(CONF_LLM_MODEL) or None), prompt=conf.get(CONF_PROMPT) or DEFAULT_PROMPT,
        history_messages=int(conf.get(CONF_HISTORY_MESSAGES, DEFAULT_HISTORY_MESSAGES)))
    await async_setup_panel(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AssistConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded and not any(e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
                            for e in hass.config_entries.async_entries(DOMAIN)):
        async_remove_panel(hass)   # the last agent is gone: no sidebar entry for a dead panel
    return unloaded
