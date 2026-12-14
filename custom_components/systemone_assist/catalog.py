"""Question definitions shared by the training-data generator and the integration.

The integration must build states and ask questions exactly like this (same instructions and
label wording) so the fine-tuned checkpoint sees what it was trained on.

Pipeline (one decision-model call per stage):
  1. category : device type (only types present in the home) + UNCLEAR / CONVERSATION / CANNOT
  2. area     : areas that have devices of that type + NOT_SPECIFIED / WHOLE_HOME
                (skipped when none of the category's devices has an area)
  3. device   : asked over device_rounds_split(): the category's devices in the chosen areas
                first, then the rest of the category; lists over MAX_LIST are split into parts of
                <= CHUNK. Options: the devices + NONE_OF_THESE (next list) + NOT_SURE (bail out).
                Devices with p >= rel * top p are taken (gold is split evenly over the intended
                devices); borderline ones get a yes/no question (q_target).
                Skipped when the category has only one device.
  4. action   : the device's actions as Home Assistant provides them + CHECK_STATE
  5. fields   : which of the chosen action's optional settings the request gives
"""

UNCLEAR = "a device, but the type is unclear"
CONVERSATION = "conversation, no device needed"
CANNOT = "cannot handle this request"
SPECIAL_CATEGORIES = [UNCLEAR, CONVERSATION, CANNOT]

NONE_OF_THESE = "none of these"  # device stage: show the next, wider list
NOT_SURE = "not sure"            # device stage: bail out (the LLM asks the user to clarify)
DEVICE_SPECIALS = [NONE_OF_THESE, NOT_SURE]
MAX_LIST = 20    # a device list longer than this is split...
CHUNK = 20       # ...into equal parts of at most this many devices

NOT_SPECIFIED = "not specified"
WHOLE_HOME = "the whole home"
CHECK_STATE = "check its state"
NO_SETTINGS = "no settings, just do it"   # fields stage: run the action with only its required fields
WRONG_DEVICE = "this is not the right device"   # action stage: the device picked does not fit the request, do nothing
ACTION_SPECIALS = [WRONG_DEVICE]

# HA domain -> category label
CATEGORY = {
    "light": "lights",
    "switch": "switches, smart plugs",
    "media_player": "speakers, TVs, media players",
    "climate": "thermostats, heating, cooling",
    "fan": "fans",
    "cover": "blinds, shades, garage doors",
    "lock": "locks",
    "valve": "water valves",
    "vacuum": "robot vacuums",
    "scene": "scenes and routines",
    "script": "scenes and routines",
    "binary_sensor": "sensors (doors, windows, motion, temperature)",
    "sensor": "sensors (doors, windows, motion, temperature)",
    "weather": "weather",
}

INSTR = {
    "category": "What type of device is the request about?",
    "area": "Which area is the request about?",
    "device": "Which device does the request refer to?",
    "target": "Does the request refer to the {label}?",
    "action": "What should be done to the device?",
}
INSTR_FOR = {  # questions that name what they are about
    "area": "Which area is the request about, for {category}?",
    "action": "What should be done to the {label}?",
    "fields": "Which action settings are relevant to the request for '{action}' on the {label}?",
}


def category_of(domain):
    """Category label for an entity"""
    return CATEGORY[domain]


def make_state(request, user_area=None):
    """The state the decision model reads: the request plus the area of the voice satellite that heard it."""
    if user_area:
        return f"Request: {request}\nThe user is in the {user_area}."
    return f"Request: {request}"


def device_label(name, area):
    return f"{name} in the {area}" if area else name


def q_category(categories):
    return {"type": "choice", "instructions": INSTR["category"],
            "criteria": list(categories) + SPECIAL_CATEGORIES}


def q_area(areas, category=None):
    """Names the device type ("Which area is the request about, for the lights?") so that in
    "close the garage door and turn off the kitchen lights" each part gets its own area."""
    if category is None:
        instr = INSTR["area"]
    else:
        instr = INSTR_FOR["area"].format(category="any devices" if category == UNCLEAR else "the " + category)
    return {"type": "choice", "instructions": instr, "criteria": list(areas) + [NOT_SPECIFIED, WHOLE_HOME]}


def q_device(labels):
    return {"type": "choice", "instructions": INSTR["device"], "criteria": list(labels) + DEVICE_SPECIALS}


def chunk(items):
    """Lists of at most MAX_LIST stay whole; longer ones split into equal parts of <= CHUNK."""
    n = len(items)
    if n <= MAX_LIST:
        return [items] if items else []
    k = -(-n // CHUNK)
    size, extra = divmod(n, k)
    out, i = [], 0
    for j in range(k):
        m = size + (1 if j < extra else 0)
        out.append(items[i:i + m])
        i += m
    return out


def device_rounds_split(devices, category, area):
    """(lists for the chosen area, lists for the rest). A multi-device request stops after the
    area's lists if they produced any device, and only goes on to the rest if they did not."""
    pool = [d for d in devices if category == UNCLEAR or d["cat"] == category]
    pool.sort(key=lambda d: (d["area"] or "", d["label"]))
    areas = {area} if isinstance(area, str) or area is None else set(area)
    areas -= {None, NOT_SPECIFIED, WHOLE_HOME}
    if not areas:
        return chunk([d["label"] for d in pool]), []
    first = [d["label"] for d in pool if d["area"] in areas]
    rest = [d["label"] for d in pool if d["area"] not in areas]
    return chunk(first), chunk(rest)


def _extended(devices):
    """Devices in the order an extended list shows them: switches first, then scripts, then the rest."""
    switches = CATEGORY["switch"]
    rank = lambda d: 0 if d["cat"] == switches else 1 if d.get("domain") == "script" else 2
    return sorted(devices, key=lambda d: (rank(d), d["area"] or "", d["label"]))


def fallback_rounds(devices, category):
    """Lists all devices outside `category`, shown when the category's lists all answered "none of these" """
    return chunk([d["label"] for d in _extended([d for d in devices if d["cat"] != category])])


def retry_rounds(devices, rejected):
    """Lists every device except the `rejected` ones, shown once when the action question said "this is
    not the right device" for every device picked"""
    return chunk([d["label"] for d in _extended([d for d in devices if d["label"] not in rejected])])


def join_names(labels):
    """"A", "A and B", "A, B and C": how a question names the devices it is about."""
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


def q_target(label):
    return {"type": "noul", "instructions": INSTR["target"].format(label=label)}


def q_action(labels, device=None, bail=False):
    """Names the device ("What should be done to the TV in the Living Room?") so that a request
    with several parts ("turn off the TV and dim the lights") maps the right part to it. With `bail`
    the model may also answer WRONG_DEVICE: the device picked earlier does not fit the request."""
    instr = INSTR["action"] if device is None else INSTR_FOR["action"].format(label=device)
    return {"type": "choice", "instructions": instr, "criteria": list(labels) + (ACTION_SPECIALS if bail else [])}


def q_fields(field_names, action, device):
    """After an action is chosen, which of its optional settings (HA's field names for that
    service, filtered to what the device supports) the request gives. The LLM then fills in only
    the values of the chosen fields (plus any required ones)."""
    return {"type": "choice", "instructions": INSTR_FOR["fields"].format(action=action, label=device),
            "criteria": list(field_names) + [NO_SETTINGS]}


def select(probs, rel=0.3, specials=()):
    """Multi-select from a choice answer: every option with p >= rel * top p. A special option
    (none of these, not sure, ...) is returned alone, and only when it is the top answer."""
    top = max(probs, key=probs.get)
    if top in specials:
        return [top]
    return [k for k, v in sorted(probs.items(), key=lambda kv: -kv[1])
            if k not in specials and v >= rel * probs[top]]
