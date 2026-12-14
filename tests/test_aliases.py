"""The alias rewrite (aliases.py): longest name wins, real names are untouched, ambiguous aliases are skipped."""
from custom_components.systemone_assist.aliases import Named, rewrite

HOME = [Named("light.overhead", "Overhead Light", []),
        Named("light.strip", "LED Strip", ["light", "strip lights", "Tom's lamp"]),
        Named("switch.fan", "Desk Fan", ["big fan"]),
        Named("switch.fan2", "Bed Fan", ["big fan"])]
AREAS = [Named("kitchen", "Kitchen", ["cooking room"]), Named("lr", "Living Room", ["lounge"])]


def run(text, resolve=None):
    table = {"light": "light.strip", "strip lights": "light.strip", "tom's lamp": "light.strip"}
    return rewrite(text, HOME, AREAS, resolve or (lambda p: table.get(p.lower())))


def test_real_name_beats_shorter_alias():
    # the LED Strip's alias "light" must not touch "overhead light"
    assert run("Turn on the overhead light")[0] == "Turn on the overhead light"


def test_alias_that_is_part_of_another_name_is_skipped():
    text, notes = run("turn on the light")
    assert text == "turn on the light"
    assert notes[0]["skipped"] == "part of another device's name"


def test_specific_alias_is_replaced():
    assert run("dim the Strip Lights please")[0] == "dim the LED Strip please"
    assert run("is tom's lamp on?")[0] == "is LED Strip on?"


def test_whole_words_only():
    assert run("turn on the strip lightsaber")[0] == "turn on the strip lightsaber"


def test_shared_alias_follows_home_assistant():
    assert run("turn on the big fan", lambda p: None)[0] == "turn on the big fan"   # HA found it ambiguous
    text, notes = run("turn on the big fan", lambda p: "switch.fan2")
    assert text == "turn on the Bed Fan" and notes[0]["name"] == "Bed Fan"


def test_area_alias():
    assert run("turn off the lights in the lounge")[0] == "turn off the lights in the Living Room"
    assert run("turn off the lights in the Kitchen")[0] == "turn off the lights in the Kitchen"
