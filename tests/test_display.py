"""display.py mirrors tables from Home Assistant's frontend; these tests fail when the frontend differs."""

import importlib.util
import json
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from custom_components.systemone_assist.display import CONVERTERS, UNITS, show  # noqa: E402

# converters the frontend has that need no conversion here (it only turns the year into text)
IGNORED_CONVERTERS = {("input_datetime", "year")}


def test_the_ui_conversions():
    assert show("light", "brightness", 255) == "100%"
    assert show("light", "brightness", 128) == "50%"
    assert show("media_player", "volume_level", 0.35) == "35%"
    assert show("media_player", "media_duration", 3725) == "1:02:05"
    assert show("media_player", "media_duration", 125) == "2:05"


def test_units_without_a_conversion():
    assert show("light", "color_temp_kelvin", 2700) == "2700 K"
    assert show("sun", "elevation", 41.5) == "41.5°"
    assert show("cover", "current_position", 30) == "30%"


def test_other_values_are_left_alone():
    assert show("light", "effect", "rainbow") == "rainbow"
    assert show("light", "brightness", None) is None
    assert show("light", "brightness", True) is True
    assert show("climate", "temperature", 21.5) == 21.5


# ---- the frontend's own tables, read from its installed bundle

def _bundle() -> str | None:
    spec = importlib.util.find_spec("hass_frontend")
    if not spec or not spec.submodule_search_locations:
        return None
    for root in spec.submodule_search_locations:
        for path in sorted((pathlib.Path(root) / "frontend_latest").glob("*.js")):
            text = path.read_text(errors="ignore")
            if 'fan:{percentage:"%"}' in text:
                return text
    return None


def _matching(text: str, start: int) -> str:
    """The text of the {...} that opens at text[start], braces and quoted strings balanced."""
    depth, quote, skip = 0, None, False
    for i in range(start, len(text)):
        c = text[i]
        if skip:
            skip = False
        elif quote:
            if c == "\\":
                skip = True
            elif c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    raise AssertionError("unbalanced braces in the frontend bundle")


def _top_level(body: str) -> list[str]:
    """The comma-separated entries of an object literal body (without its outer braces)."""
    out, depth, quote, last = [], 0, None, 0
    for i, c in enumerate(body):
        if quote:
            quote = None if c == quote else quote
        elif c in "\"'`":
            quote = c
        elif c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
        elif c == "," and depth == 0:
            out.append(body[last:i])
            last = i + 1
    out.append(body[last:])
    return [e for e in out if e.strip()]


@pytest.fixture(scope="module")
def bundle():
    text = _bundle()
    if text is None:
        pytest.skip("the Home Assistant frontend is not installed")
    return text


def test_units_match_the_frontend(bundle):
    start = bundle.index("{climate:{humidity:")
    literal = _matching(bundle, start)
    frontend = json.loads(re.sub(r"([{,])([A-Za-z_][A-Za-z_0-9]*):", r'\1"\2":', literal))
    assert frontend == UNITS


def test_converters_match_the_frontend(bundle):
    start = bundle.index("{light:{brightness:")
    literal = _matching(bundle, start)
    found = set()
    for domain_entry in _top_level(literal[1:-1]):
        domain, _, block = domain_entry.partition(":")
        for entry in _top_level(block.strip()[1:-1]):
            attribute, _, body = entry.partition(":")
            assert "=>" in body, f"{domain}.{attribute} is not a converter function"
            found.add((domain.strip(), attribute.strip()))
    assert found - IGNORED_CONVERTERS == set(CONVERTERS)
