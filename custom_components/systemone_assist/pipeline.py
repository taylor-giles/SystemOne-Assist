"""The decision pipeline.

The decision model makes every decision; this module asks the questions:

  1. category  (multi-select: several categories run one sub-pipeline each)
  2. area      (multi-select; skipped when the category has no areas)
  3. device    over catalog.device_rounds_split lists: NONE_OF_THESE moves to the next list,
               NOT_SURE bails out; devices in the borderline band get a yes/no check
  4. action    named for the device(s): the device's own actions as Home Assistant provides them
               (services.py), plus CHECK_STATE; several allowed; a same-domain group that gets
               several actions is asked again per device
  5. fields    for an action with optional settings: which of them the request gives
               (NO_SETTINGS = none). Required settings are always filled. The LLM later fills in
               only the values of these fields; it never chooses them.

The result is a Plan; executing it and writing the reply happen elsewhere.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .catalog import (ACTION_SPECIALS, CANNOT, CHECK_STATE, CONVERSATION, DEVICE_SPECIALS, NO_SETTINGS, NONE_OF_THESE,
                      NOT_SPECIFIED, NOT_SURE, SPECIAL_CATEGORIES, UNCLEAR, device_rounds_split, fallback_rounds, join_names, q_action,
                      q_area, q_category, q_device, q_fields, q_target, retry_rounds, select)
from .servers import ServerError

REL = 0.3   # keep options with p >= REL * top p
LOW = 0.15  # options in [LOW, REL) * top p get a yes/no check (devices only)
# The action question offers "this is not the right device" (a way out when the device picked earlier does not
# fit the request). The decision model must be trained with that option (checkpoints v7 and later); the
# earlier ones were not, so it stays off until one of those is served.
ACTION_BAILOUT = True

Ask = Callable[[dict], Awaitable[dict]]  # one question -> its answer dict


@dataclass
class Field:
    """One setting of an action, as Home Assistant describes it for this device."""

    key: str                  # service data key, e.g. "rgb_color"
    name: str                 # HA's display name, e.g. "Color" (what the model sees)
    description: str
    required: bool
    schema: dict | None       # JSON schema for the LLM; None when `fixed` is set
    fixed: object = None      # a constant value (HA "constant" selector): no LLM needed


@dataclass
class Action:
    """One thing a device can do: an HA service that applies to it, with its applicable fields."""

    service: str              # "light.turn_on"
    name: str                 # HA's display name, e.g. "Turn on light" (what the model sees)
    fields: list[Field] = field(default_factory=list)
    returns_data: bool = False   # only answers with data and changes nothing: read for CHECK_STATE, never offered

    @property
    def optional(self) -> list[Field]:
        return [f for f in self.fields if not f.required]


@dataclass
class Device:
    entity_id: str
    label: str          # "Desk Lamp in the Office" (what the model sees)
    name: str
    cat: str            # catalog.category_of(...)
    area: str | None
    domain: str
    actions: list[Action] = field(default_factory=list)

    def as_option(self) -> dict:
        return {"label": self.label, "cat": self.cat, "area": self.area, "domain": self.domain}

    def action(self, name: str) -> Action | None:
        return next((a for a in self.actions if a.name == name), None)

    def action_names(self) -> list[str]:
        return [a.name for a in self.actions if not a.returns_data] + [CHECK_STATE]

    @property
    def queries(self) -> list[Action]:
        return [a for a in self.actions if a.returns_data]


@dataclass
class Step:
    """One decided action on one device."""

    device: Device
    action: str                                       # an Action.name of the device, or CHECK_STATE
    fields: list[str] = field(default_factory=list)   # Field.keys the model chose (required ones are added later)


@dataclass
class Plan:
    kind: str                  # "conversation" | "cannot" | "actions" | "not_sure" | "nothing" | "error"
    steps: list[Step] = field(default_factory=list)
    not_sure: list[str] = field(default_factory=list)   # categories where the model bailed out
    trace: list[str] = field(default_factory=list)
    calls: int = 0
    events: list[dict] = field(default_factory=list)   # every question and answer, in order
    retried: bool = False      # the one retry after "wrong device" has been used


async def decide(state: str, devices: list[Device], ask: Ask, rel: float = REL, low: float = LOW,
                 seed: int | None = None, events: list[dict] | None = None) -> Plan:
    """Run the staged questions for one request. `ask(question)` returns that question's answer.
    Each question is appended to `events` (also Plan.events) as it is answered, so the record
    survives a decision-model failure halfway through."""
    rng = random.Random(seed)
    plan = Plan(kind="nothing", events=events if events is not None else [])
    by_label = {d.label: d for d in devices}
    options = [d.as_option() for d in devices]

    async def ask1(q: dict) -> dict:
        plan.calls += 1
        event = {"kind": "decision", "question": q["instructions"], "options": q.get("criteria")}
        plan.events.append(event)
        start = time.monotonic()
        answer = await ask(q)
        event["ms"] = round((time.monotonic() - start) * 1000)
        if "probabilities" in answer:
            event["answer"] = {k: round(v, 3) for k, v in sorted(answer["probabilities"].items(), key=lambda kv: -kv[1])}
        else:
            event["answer"] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in answer.items()}
        return answer

    def picked(value):
        """Note what the pipeline took from the last answer."""
        plan.events[-1]["picked"] = list(value) if isinstance(value, list) else value  # a copy: lists grow later
        return value

    def shuffled(xs):
        xs = list(xs)
        rng.shuffle(xs)  # training shuffled options; keep inference order-neutral too
        return xs

    categories = sorted({d.cat for d in devices})
    all_areas = sorted({d.area for d in devices if d.area})
    cat_probs = (await ask1(q_category(shuffled(categories))))["probabilities"]
    cats = picked(select(cat_probs, rel, SPECIAL_CATEGORIES[1:]))  # UNCLEAR still runs a sub-pipeline
    plan.trace.append(f"category={cats}")
    if cats == [CONVERSATION]:
        plan.kind = "conversation"
        return plan
    if cats == [CANNOT]:
        plan.kind = "cannot"
        return plan

    async def pick_devices(cat: str, lists: list[list[str]], stops: tuple) -> list[str]:
        """Ask the device question over `lists` in order. It stops at the first list that matched, or, once
        something matched, at a list in `stops` (the chosen areas / the category ended). "not sure" bails out
        (the category goes to plan.not_sure)."""
        selected: list[str] = []
        for r, labels in enumerate(lists):
            if selected and (r in stops or not stops):
                break  # matched: do not widen
            probs = (await ask1(q_device(shuffled(labels))))["probabilities"]
            got = picked(select(probs, rel, DEVICE_SPECIALS))
            if got == [NOT_SURE]:
                plan.not_sure.append(cat)
                plan.trace.append(f"[{cat}] list{r + 1}: not sure")
                break
            if got == [NONE_OF_THESE]:
                plan.trace.append(f"[{cat}] list{r + 1}: none of these")
                continue
            top = max(v for k, v in probs.items() if k not in DEVICE_SPECIALS)
            for label in labels:  # borderline devices: confirm each with a yes/no
                if label not in got and low * top <= probs.get(label, 0) < rel * top:
                    if picked((await ask1(q_target(label)))["noul"] > 0.5):
                        got.append(label)
            selected += got
            plan.trace.append(f"[{cat}] list{r + 1}: {got}")
        return selected

    async def run_actions(cat: str, selected: list[str]) -> list[str]:
        """Ask the action and fields questions for the devices picked and add their steps to the plan.
        Returns the labels the model rejected ("this is not the right device")."""
        rejected: list[str] = []

        groups: dict[str, list[Device]] = {}
        for label in selected:
            groups.setdefault(by_label[label].domain, []).append(by_label[label])
        for domain, group in groups.items():
            opts = list(dict.fromkeys(a for d in group for a in d.action_names()))
            names = [d.label for d in group]
            name = join_names(names)
            acts = (picked(select((await ask1(q_action(shuffled(opts), name, ACTION_BAILOUT)))["probabilities"], rel,
                                  ACTION_SPECIALS)) if len(opts) + ACTION_BAILOUT > 1 else opts)
            if acts == ACTION_SPECIALS:   # the decision model says these are the wrong devices: do nothing to them
                rejected += names
                plan.trace.append(f"[{cat}] wrong device: {names}")
                continue
            per_device = {d.label: acts for d in group}
            if len(group) > 1 and (len(acts) > 1 or any(set(d.action_names()) != set(opts) for d in group)):
                # several devices: each answers for itself when they got different actions or do not
                # all offer the same ones
                for d in group:
                    o = d.action_names()
                    per_device[d.label] = picked(select(
                        (await ask1(q_action(shuffled(o), d.label, ACTION_BAILOUT)))["probabilities"], rel, ACTION_SPECIALS))
                    if per_device[d.label] == ACTION_SPECIALS:
                        per_device[d.label] = []
                        rejected.append(d.label)
                        plan.trace.append(f"[{cat}] wrong device: {d.label}")
            # which optional settings each device's action gets: asked per device and action, over that
            # device's own applicable fields (HA display names)
            chosen_fields: dict[tuple[str, str], list[str]] = {}
            for d in group:
                for action in per_device[d.label]:
                    act = d.action(action)
                    if action == CHECK_STATE:
                        plan.steps.append(Step(d, action, []))
                    elif act:   # (a device of the group may not offer the group's action)
                        if act.optional:
                            optional = shuffled([f.name for f in act.optional])
                            got = picked(select((await ask1(q_fields(optional, action, d.label)))["probabilities"],
                                                rel, [NO_SETTINGS]))
                            chosen_fields[d.label, action] = [] if got == [NO_SETTINGS] else got
                        keys = [f.key for f in act.fields if f.name in chosen_fields.get((d.label, action), [])]
                        plan.steps.append(Step(d, action, keys))
            plan.trace.append(f"[{cat}] actions: " + "; ".join(
                f"{d.name}: " + ", ".join(a + (f" {chosen_fields[d.label, a]}" if chosen_fields.get((d.label, a)) else "")
                                          for a in per_device[d.label]) for d in group))
        return rejected

    for cat in cats:
        pool = [d for d in devices if cat == UNCLEAR or d.cat == cat]
        if not pool:
            continue
        areas = all_areas if cat == UNCLEAR else sorted({d.area for d in pool if d.area})
        chosen = [NOT_SPECIFIED]
        if areas:
            area_probs = (await ask1(q_area(shuffled(areas), cat)))["probabilities"]
            chosen = picked(select(area_probs, rel))
            plan.trace.append(f"[{cat}] area={chosen}")
        first, rest = device_rounds_split(options, cat, chosen)
        # the category is only a filter: when every list of it says "none of these", show the other
        # categories' devices too (switches first, then scripts)
        other = [] if cat == UNCLEAR else fallback_rounds(options, cat)
        selected = await pick_devices(cat, first + rest + other, (len(first), len(first) + len(rest)))
        if cat in plan.not_sure:
            continue
        rejected = await run_actions(cat, selected)
        if selected and set(rejected) >= set(selected) and not plan.retried:
            # the action question said "wrong device" for everything picked: once per request, show every
            # other device (switches, then scripts, first) and start again
            plan.retried = True
            plan.trace.append(f"[{cat}] retry without {rejected}")
            selected = await pick_devices(cat, retry_rounds(options, set(rejected)), ())
            if not selected and cat not in plan.not_sure:
                plan.not_sure.append(cat)   # nothing else fits either: the LLM asks which device they mean
            if cat in plan.not_sure:
                continue
            rejected = await run_actions(cat, selected)
        if selected and set(rejected) >= set(selected):   # every device picked was rejected: the LLM asks which one
            plan.not_sure.append(cat)

    if plan.steps:
        plan.kind = "actions"
    elif plan.not_sure:
        plan.kind = "not_sure"
    return plan


def parse_params(text: str) -> dict:
    """The extra request fields from config text: a JSON object, or empty for none. ValueError if not."""
    if not text.strip():
        return {}
    params = json.loads(text)
    if not isinstance(params, dict):
        raise ValueError("not a JSON object")
    return params


def request_body(state: str, q: dict, model: str | None, params: dict | None = None) -> dict:
    """The body of one /v1/systemone request: a single question about `state`, plus any extra
    fields the server needs (`params`, which cannot replace the fields below)."""
    body = {**(params or {}), "state": state, "questions": {"q": q}}
    if model:
        body["model"] = model
    return body


def make_asker(pinned, state: str, model: str | None, params: dict | None = None) -> Ask:
    """An `ask` bound to one request's state, sending each question to the decision model's server pool."""

    async def ask(q: dict) -> dict:
        data = await pinned.post("/v1/systemone", request_body(state, q, model, params))
        return data["answers"]["q"]

    return ask


PROBE_STATE = "Request: turn on the light"
PROBE_QUESTION = q_category(["lights"])


async def probe(pool, model: str | None, params: dict | None = None) -> bool:
    """Whether the server(s) of `pool` answer a one-question request for `model` with probabilities.
    This checks the protocol and the model name, whatever decision model runs behind the URL."""
    try:
        _, data = await pool.post("/v1/systemone", request_body(PROBE_STATE, PROBE_QUESTION, model, params), timeout=10)
        probabilities = data["answers"]["q"]["probabilities"]
    except (ServerError, KeyError, TypeError):
        return False
    return isinstance(probabilities, dict) and bool(probabilities)
