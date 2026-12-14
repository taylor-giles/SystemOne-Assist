"""Home Assistant aliases: swap an alias in the request for the device's (or area's) real name.

The decision model was trained on real device names, so "turn off the big light" is easier for it as
"turn off the Overhead Light". Names and aliases come from Home Assistant (entity and area registries);
which device an alias means is decided by Home Assistant's own matcher (`intent.async_match_targets`,
passed in as `resolve`), so duplicates are handled the way Assist handles them.

Rules, so that a short alias cannot damage a longer name:
  * names and aliases compete together; the longest phrase wins and each span of the request is used once
    ("turn on the overhead light" keeps the Overhead Light even if another device has the alias "light");
  * a real name is never rewritten;
  * an alias that is only a part of another device's name or alias is skipped (ambiguous by construction);
  * whole words only, case and punctuation ignored.
No HA imports here; tests/test_aliases.py covers it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable


def tokens(phrase: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", phrase.lower()))


def _pattern(key: tuple[str, ...]) -> re.Pattern:
    return re.compile(r"(?<!\w)" + r"[\W_]+".join(map(re.escape, key)) + r"(?!\w)", re.IGNORECASE)


def _inside(key: tuple[str, ...], other: tuple[str, ...]) -> bool:
    """`key` is a strict, contiguous part of `other`."""
    n = len(key)
    return len(other) > n and any(other[i:i + n] == key for i in range(len(other) - n + 1))


@dataclass
class Named:
    """An entity or an area: its real name and the other phrases that mean it."""

    id: str
    name: str
    aliases: list[str]


def rewrite(text: str, entities: list[Named], areas: list[Named],
            resolve: Callable[[str], str | None]) -> tuple[str, list[dict]]:
    """(the request with aliases replaced by real names, one note per alias seen).
    `resolve(phrase)` returns the entity id Home Assistant matches the phrase to, or None."""
    names = {n.id: tokens(n.name) for n in entities}
    entity_keys: dict[tuple[str, ...], set[str]] = {}
    for n in entities:
        for phrase in [n.name, *n.aliases]:
            if key := tokens(phrase):
                entity_keys.setdefault(key, set()).add(n.id)
    area_keys: dict[tuple[str, ...], set[str]] = {}
    for a in areas:
        for phrase in [a.name, *a.aliases]:
            if key := tokens(phrase):
                area_keys.setdefault(key, set()).add(a.id)

    spans = []   # (start, end, key): every place a phrase occurs
    for key in set(entity_keys) | set(area_keys):
        spans += [(m.start(), m.end(), key) for m in _pattern(key).finditer(text)]
    spans.sort(key=lambda s: (-len(s[2]), -(s[1] - s[0]), s[0]))
    taken: list[tuple[int, int, tuple[str, ...]]] = []
    for s in spans:
        if all(s[1] <= t[0] or s[0] >= t[1] for t in taken):
            taken.append(s)

    by_id = {n.id: n for n in entities}
    area_by_id = {a.id: a for a in areas}
    notes: list[dict] = []
    edits: list[tuple[int, int, str]] = []
    for start, end, key in sorted(taken):
        said = text[start:end]
        if key in entity_keys:
            real = [i for i in entity_keys[key] if names[i] == key]
            if real:
                continue   # a real device name: leave it
            note = {"alias": said, "kind": "device"}
            target = resolve(said)
            if target is None or target not in by_id:
                notes.append({**note, "skipped": "Home Assistant matched no single device"})
            elif any(_inside(key, k) for k, ids in entity_keys.items() if ids - {target}):
                notes.append({**note, "skipped": "part of another device's name"})
            else:
                notes.append({**note, "name": by_id[target].name})
                edits.append((start, end, by_id[target].name))
        elif key in area_keys:
            if any(tokens(area_by_id[i].name) == key for i in area_keys[key]):
                continue   # a real area name
            note = {"alias": said, "kind": "area"}
            if len(area_keys[key]) != 1:
                notes.append({**note, "skipped": "alias of several areas"})
            elif any(_inside(key, k) for k in list(entity_keys) + list(area_keys) if k != key):
                notes.append({**note, "skipped": "part of a longer name"})
            else:
                name = area_by_id[next(iter(area_keys[key]))].name
                notes.append({**note, "name": name})
                edits.append((start, end, name))
    for start, end, name in sorted(edits, reverse=True):
        text = text[:start] + name + text[end:]
    return text, notes
