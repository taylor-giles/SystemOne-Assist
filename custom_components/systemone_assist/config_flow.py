"""Config flow: ordered server lists for the decision model and the LLM, checked before saving."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (NumberSelector, NumberSelectorConfig, NumberSelectorMode, TextSelector,
                                            TextSelectorConfig, TextSelectorType)

from .const import (CONF_DECISION_API_KEY, CONF_DECISION_MODEL, CONF_DECISION_PARAMS, CONF_DECISION_URLS,
                    CONF_HISTORY_MESSAGES, CONF_LLM_API_KEY, CONF_LLM_MODEL, CONF_LLM_URLS, CONF_PROMPT, DEFAULT_DECISION_MODEL,
                    DEFAULT_DECISION_PARAMS, DEFAULT_HISTORY_MESSAGES, DEFAULT_PROMPT, DOMAIN)
from .pipeline import parse_params, probe
from .servers import ServerPool, parse_urls

MULTILINE = TextSelector(TextSelectorConfig(multiline=True))
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
TEXT = TextSelector()
HISTORY = NumberSelector(NumberSelectorConfig(min=0, max=50, step=1, mode=NumberSelectorMode.BOX))


def _schema(defaults: dict[str, Any]) -> vol.Schema:
    def d(key, fallback=""):
        return {"default": defaults.get(key, fallback)}

    return vol.Schema({
        vol.Required(CONF_DECISION_URLS, **d(CONF_DECISION_URLS)): MULTILINE,
        vol.Required(CONF_DECISION_MODEL, **d(CONF_DECISION_MODEL, DEFAULT_DECISION_MODEL)): TEXT,
        vol.Optional(CONF_DECISION_API_KEY, **d(CONF_DECISION_API_KEY)): PASSWORD,
        vol.Optional(CONF_DECISION_PARAMS, **d(CONF_DECISION_PARAMS, DEFAULT_DECISION_PARAMS)): MULTILINE,
        vol.Required(CONF_LLM_URLS, **d(CONF_LLM_URLS)): MULTILINE,
        vol.Optional(CONF_LLM_MODEL, **d(CONF_LLM_MODEL)): TEXT,
        vol.Optional(CONF_LLM_API_KEY, **d(CONF_LLM_API_KEY)): PASSWORD,
        vol.Optional(CONF_HISTORY_MESSAGES, **d(CONF_HISTORY_MESSAGES, DEFAULT_HISTORY_MESSAGES)): HISTORY,
        vol.Optional(CONF_PROMPT, **d(CONF_PROMPT, DEFAULT_PROMPT)): TextSelector(TextSelectorConfig(multiline=True)),
    })


async def validate(hass: HomeAssistant, data: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """(errors, placeholders). At least one server of each list must answer: a decision-model server
    must answer a test question for the configured model, an LLM server must list its models."""
    errors, placeholders = {}, {}
    session = async_get_clientsession(hass)
    decision_urls, llm_urls = parse_urls(data[CONF_DECISION_URLS]), parse_urls(data[CONF_LLM_URLS])
    if not decision_urls or not all(u.startswith(("http://", "https://")) for u in decision_urls):
        errors[CONF_DECISION_URLS] = "invalid_urls"
    if not llm_urls or not all(u.startswith(("http://", "https://")) for u in llm_urls):
        errors[CONF_LLM_URLS] = "invalid_urls"
    try:
        params = parse_params(data.get(CONF_DECISION_PARAMS) or "")
    except ValueError:  # includes JSON syntax errors
        errors[CONF_DECISION_PARAMS] = "invalid_params"
    if errors:
        return errors, placeholders

    model = data.get(CONF_DECISION_MODEL) or DEFAULT_DECISION_MODEL
    api_key = data.get(CONF_DECISION_API_KEY) or None
    for url in decision_urls:  # each server on its own, without failover
        if await probe(ServerPool(session, [url], api_key=api_key, name="decision model server"), model, params):
            break
    else:
        errors[CONF_DECISION_URLS] = "decision_unreachable"
        placeholders["model"] = model

    llm = ServerPool(session, llm_urls, api_key=data.get(CONF_LLM_API_KEY) or None, name="LLM server")
    if all(err is not None for err in (await llm.probe("/v1/models")).values()):
        errors[CONF_LLM_URLS] = "llm_unreachable"
    return errors, placeholders


class SystemOneAssistConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors, placeholders = {}, {}
        if user_input is not None:
            errors, placeholders = await validate(self.hass, user_input)
            if not errors:
                return self.async_create_entry(title="System One Assist", data=user_input)
        return self.async_show_form(step_id="user", data_schema=_schema(user_input or {}), errors=errors,
                                    description_placeholders=placeholders or {"model": DEFAULT_DECISION_MODEL})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> SystemOneAssistOptionsFlow:
        return SystemOneAssistOptionsFlow()


class SystemOneAssistOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors, placeholders = {}, {}
        if user_input is not None:
            errors, placeholders = await validate(self.hass, user_input)
            if not errors:
                return self.async_create_entry(data=user_input)
        current = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_schema(user_input or current), errors=errors,
                                    description_placeholders=placeholders or {"model": DEFAULT_DECISION_MODEL})
