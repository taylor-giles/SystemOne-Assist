"""Each device's actions, as Home Assistant itself describes them.

Nothing here knows what a light or a thermostat can do. For every exposed entity:
  * the actions are the services of its domain whose target filter matches it (HA's own rule:
    any listed feature set fully supported; integration and device class must match), minus
    services with no entity target. Services that only return data (a forecast, say) are kept but
    flagged `returns_data`: they are never offered as actions, and answer "check its state";
  * each action's fields are those whose filter matches the entity (supported features, or
    attribute values such as supported_color_modes), with HA's selector turned into a JSON schema
    for the LLM. A field whose selector cannot be filled from speech (an entity, an area, a
    template, ...) is left out; an action whose required field cannot be filled is left out;
  * names and descriptions come from HA's translations ("Turn on light", field "Color").

Device attributes refine the schemas generically: a "state" selector's choices come from the
attribute `<name>_list` or `<name>s` (source_list, hvac_modes, effect_list, preset_modes, ...),
and numbers are bounded by attributes `min_<field>` / `max_<field>` when the entity has them.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import HomeAssistant, State, SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.translation import async_get_translations

from .pipeline import Action, Field

_LOGGER = logging.getLogger(__name__)


class ServiceCatalog:
    """HA's service descriptions and their English names, loaded once per request."""

    def __init__(self, hass: HomeAssistant, descriptions: dict, translations: dict[str, str]) -> None:
        self.hass, self.descriptions, self.tr = hass, descriptions, translations

    @classmethod
    async def load(cls, hass: HomeAssistant, domains: set[str]) -> "ServiceCatalog":
        descriptions = await async_get_all_descriptions(hass)
        translations = await async_get_translations(hass, "en", "services", domains)
        return cls(hass, descriptions, translations)

    def _name(self, domain: str, service: str, key: str | None = None, what: str = "name") -> str | None:
        path = f"component.{domain}.services.{service}" + (f".fields.{key}" if key else "") + f".{what}"
        return self.tr.get(path)

    def actions_for(self, state: State) -> list[Action]:
        domain = state.domain
        entry = er.async_get(self.hass).async_get(state.entity_id)
        actions: list[Action] = []
        for service, desc in (self.descriptions.get(domain) or {}).items():
            target = desc.get("target") or {}
            if "entity" not in target or not _target_matches(target["entity"], state, entry):
                continue
            fields, ok = [], True
            for key, fdesc in _flatten(desc.get("fields") or {}):
                if fdesc.get("filter") and not _filter_matches(fdesc["filter"], state):
                    continue
                made = self._field(domain, service, key, fdesc, state)
                if made is None:
                    if fdesc.get("required"):
                        ok = False  # a required value we cannot work out from speech
                        break
                    continue
                fields.append(made)
            if not ok:
                continue
            seen: dict[str, int] = {}
            for f in fields:  # two fields with one display name: tell them apart
                seen[f.name] = seen.get(f.name, 0) + 1
            for f in fields:
                if seen[f.name] > 1:
                    f.name = f"{f.name} ({f.key})"
            name = self._name(domain, service) or service.replace("_", " ").capitalize()
            returns_data = self.hass.services.supports_response(domain, service) == SupportsResponse.ONLY
            actions.append(Action(service=f"{domain}.{service}", name=name, fields=fields, returns_data=returns_data))
        counts: dict[str, int] = {}
        for a in actions:
            counts[a.name] = counts.get(a.name, 0) + 1
        for a in actions:
            if counts[a.name] > 1:
                a.name = f"{a.name} ({a.service})"
        return actions

    def _field(self, domain: str, service: str, key: str, fdesc: dict, state: State) -> Field | None:
        selector = fdesc.get("selector") or {}
        kind = next(iter(selector), None)
        config = selector.get(kind) or {}
        name = self._name(domain, service, key) or key.replace("_", " ").capitalize()
        description = self._name(domain, service, key, "description") or ""
        required = bool(fdesc.get("required"))
        if kind == "constant":
            return Field(key, name, description, required, None, fixed=config.get("value", True))
        schema = selector_schema(kind, config, key, fdesc, state)
        if schema is None:
            return None
        schema = {**schema, "description": " ".join(p for p in (f"{name}.", description, schema.get("description")) if p)}
        return Field(key, name, description, required, schema)


def _flatten(fields: dict) -> list[tuple[str, dict]]:
    """Fields, with collapsible sections ("additional_fields", "temperature_range") opened."""
    out = []
    for key, desc in fields.items():
        if "selector" not in desc and isinstance(desc.get("fields"), dict):
            out += _flatten(desc["fields"])
        else:
            out.append((key, desc))
    return out


def _features(state: State) -> int:
    return int(state.attributes.get(ATTR_SUPPORTED_FEATURES) or 0)


def _features_match(required: list[int], state: State) -> bool:
    have = _features(state)
    return any(have & int(f) == int(f) for f in required)


def _target_matches(filters: list[dict] | dict, state: State, entry: er.RegistryEntry | None) -> bool:
    for flt in filters if isinstance(filters, list) else [filters]:
        domains = flt.get("domain")
        if domains and state.domain not in (domains if isinstance(domains, list) else [domains]):
            continue
        if flt.get("integration") and (entry is None or entry.platform != flt["integration"]):
            continue
        classes = flt.get("device_class")
        if classes and state.attributes.get("device_class") not in (classes if isinstance(classes, list) else [classes]):
            continue
        if flt.get("supported_features") and not _features_match(flt["supported_features"], state):
            continue
        return True
    return False


def _filter_matches(flt: dict, state: State) -> bool:
    if "supported_features" in flt and not _features_match(flt["supported_features"], state):
        return False
    for attr, wanted in (flt.get("attribute") or {}).items():
        have = state.attributes.get(attr)
        have = set(have) if isinstance(have, (list, tuple, set)) else {have}
        if not have & set(wanted):
            return False
    return True


def _choices(state: State, attr: str) -> list | None:
    for cand in (f"{attr}_list", f"{attr}s"):
        value = state.attributes.get(cand)
        if isinstance(value, (list, tuple)) and value:
            return [str(v) for v in value]
    return None


def selector_schema(kind: str | None, config: dict, key: str, fdesc: dict, state: State) -> dict | None:
    """A JSON schema for an HA selector, or None when speech cannot fill it."""
    attrs = state.attributes
    if kind == "number":
        lo, hi, step = config.get("min"), config.get("max"), config.get("step", 1)
        lo = attrs.get(f"min_{key}", lo)
        hi = attrs.get(f"max_{key}", hi)
        whole = isinstance(step, (int, float)) and float(step).is_integer() and all(
            v is None or float(v).is_integer() for v in (lo, hi))
        schema: dict[str, Any] = {"type": "integer" if whole else "number"}
        if lo is not None:
            schema["minimum"] = int(lo) if whole else lo
        if hi is not None:
            schema["maximum"] = int(hi) if whole else hi
        if config.get("unit_of_measurement"):
            schema["description"] = f"In {config['unit_of_measurement']}."
        return schema
    if kind == "color_temp":
        lo = attrs.get(f"min_{key}", config.get("min"))
        hi = attrs.get(f"max_{key}", config.get("max"))
        schema = {"type": "integer", "description": f"In {config.get('unit', 'kelvin')}."}
        if lo is not None:
            schema["minimum"] = int(lo)
        if hi is not None:
            schema["maximum"] = int(hi)
        return schema
    if kind == "boolean":
        return {"type": "boolean"}
    if kind == "text":
        return {"type": "array", "items": {"type": "string"}} if config.get("multiple") else {"type": "string"}
    if kind == "select":
        options = [o["value"] if isinstance(o, dict) else o for o in (config.get("options") or [])]
        if not options:
            return {"type": "string"}
        one = {"type": "string", "enum": [str(o) for o in options]}
        return {"type": "array", "items": one} if config.get("multiple") else one
    if kind == "state":
        options = _choices(state, config.get("attribute") or key)
        hide = set(config.get("hide_states") or [])
        if options:
            return {"type": "string", "enum": [o for o in options if o not in hide]}
        return {"type": "string"}
    if kind == "color_rgb":
        return {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 255},
                "minItems": 3, "maxItems": 3}
    if kind == "object":
        try:  # an untyped object with a list example ("[300, 70]"): a list of that many numbers
            example = json.loads(fdesc.get("example") or "")
        except ValueError:
            return None
        if isinstance(example, list) and example and all(isinstance(v, (int, float)) for v in example):
            item = {"type": "integer" if all(isinstance(v, int) for v in example) else "number"}
            return {"type": "array", "items": item, "minItems": len(example), "maxItems": len(example)}
        return None
    if kind == "media":
        return {"type": "object", "properties": {
            "media_content_id": {"type": "string", "description": "What to play (a search query or an ID)."},
            "media_content_type": {"type": "string", "enum": ["music", "playlist", "artist", "album", "track",
                                                               "podcast", "radio", "video", "channel"]}},
                "required": ["media_content_id", "media_content_type"]}
    if kind == "duration":
        return {"type": "object", "properties": {k: {"type": "integer", "minimum": 0}
                                                 for k in ("hours", "minutes", "seconds")}}
    if kind in ("time", "date", "datetime"):
        fmt = {"time": "HH:MM:SS", "date": "YYYY-MM-DD", "datetime": "YYYY-MM-DD HH:MM:SS"}[kind]
        return {"type": "string", "description": f"Format {fmt}."}
    return None  # entity, area, device, target, template, action, location, ...


def coerce(value: Any, schema: dict) -> Any:
    """Check an LLM value against a schema from selector_schema; clamp numbers. ValueError if unusable."""
    t = schema.get("type")
    if t in ("integer", "number"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"expected a number, got {value!r}")
        if "minimum" in schema:
            value = max(schema["minimum"], value)
        if "maximum" in schema:
            value = min(schema["maximum"], value)
        return int(round(value)) if t == "integer" else value
    if t == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"expected true or false, got {value!r}")
        return value
    if t == "string":
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"expected text, got {value!r}")
        if "enum" in schema and value not in schema["enum"]:
            match = next((o for o in schema["enum"] if o.lower() == value.strip().lower()), None)
            if match is None:
                raise ValueError(f"{value!r} is not one of the choices")
            value = match
        return value
    if t == "array":
        if not isinstance(value, list):
            raise ValueError(f"expected a list, got {value!r}")
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            raise ValueError(f"expected {schema.get('minItems')} values, got {len(value)}")
        return [coerce(v, schema.get("items") or {}) for v in value]
    if t == "object":
        if not isinstance(value, dict):
            raise ValueError(f"expected an object, got {value!r}")
        props = schema.get("properties") or {}
        missing = [k for k in schema.get("required", []) if k not in value]
        if missing:
            raise ValueError(f"missing {missing}")
        return {k: coerce(v, props[k]) if k in props else v for k, v in value.items() if k in props or not props}
    return value
