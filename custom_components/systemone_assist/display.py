"""How Home Assistant's own UI shows device attributes: their units and value conversions.

The state of a light holds `brightness` as 0-255 and a media player's `volume_level` as 0-1, but the UI
shows percentages. Nothing in the backend marks that, so the UI does it from two tables in its
frontend (the entity attribute formatting code). They are mirrored here, keyed by domain and attribute
name like the frontend does, and tests/test_display.py reads the installed frontend bundle and fails
when its tables differ from these.
"""

from __future__ import annotations

# domain -> attribute -> unit shown after the value
UNITS: dict[str, dict[str, str]] = {
    "climate": {"humidity": "%", "current_humidity": "%", "target_humidity_low": "%", "target_humidity_high": "%",
                "target_humidity_step": "%", "min_humidity": "%", "max_humidity": "%"},
    "cover": {"current_position": "%", "current_tilt_position": "%"},
    "fan": {"percentage": "%"},
    "humidifier": {"humidity": "%", "current_humidity": "%", "min_humidity": "%", "max_humidity": "%",
                   "target_humidity_step": "%"},
    "light": {"color_temp": "mired", "max_mireds": "mired", "min_mireds": "mired", "color_temp_kelvin": "K",
              "min_color_temp_kelvin": "K", "max_color_temp_kelvin": "K", "brightness": "%"},
    "sun": {"azimuth": "°", "elevation": "°"},
    "valve": {"current_position": "%"},
    "sensor": {"battery_level": "%"},
    "media_player": {"volume_level": "%"},
}


def _duration(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


# (domain, attribute) -> state value to the number the UI shows. The frontend also converts
# input_datetime.year (to text), which needs no conversion here.
CONVERTERS = {
    ("light", "brightness"): lambda v: round(v / 255 * 100),
    ("media_player", "volume_level"): lambda v: round(100 * v),
    ("media_player", "media_duration"): _duration,
}

NO_SPACE_UNITS = {"%", "°"}


def show(domain: str, attribute: str, value):
    """The value as the UI shows it, with its unit; the value itself when the UI has nothing special."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    convert = CONVERTERS.get((domain, attribute))
    if convert:
        value = convert(value)
    unit = UNITS.get(domain, {}).get(attribute)
    if not unit:
        return value
    return f"{value}{unit}" if unit in NO_SPACE_UNITS else f"{value} {unit}"
