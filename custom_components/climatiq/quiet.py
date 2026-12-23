"""Per-head quiet capabilities. Only explicit, reversible transitions are offered."""

import re

from homeassistant.helpers import entity_registry as er

from .fan_levels import _percent, lowest_level

ATTR = {"preset": "preset_mode", "fan_mode": "fan_mode"}
DOMAINS = ("switch", "input_boolean")


def labels(device, kind):
    values = device.attributes.get(ATTR[kind] + "s") if device else None
    if not isinstance(values, (list, tuple)):
        return []
    return [
        v
        for v in values
        if isinstance(v, str) and v and v not in ("unknown", "unavailable")
    ]


def _normal_preset(device, label):
    return next(
        (
            m
            for m in labels(device, "preset")
            if m.casefold() in ("none", "normal", "off") and m != label
        ),
        None,
    )


def valid(hass, climate, control):
    kind = control["kind"]
    if kind == "switch":
        entity = control.get("entity")
        return bool(
            entity and entity.partition(".")[0] in DOMAINS and hass.states.get(entity)
        )
    label = control.get("label")
    return (
        kind in ATTR
        and label in labels(hass.states.get(climate), kind)
        and (kind != "fan_mode" or _percent(label) is None)
        and (
            kind != "preset"
            or _normal_preset(hass.states.get(climate), label) is not None
        )
    )


def suggest(hass, climate):
    device = hass.states.get(climate)
    if not device:
        return {}
    registry = er.async_get(hass)
    owner = registry.async_get(climate)

    def matches(value):
        return any(
            word in value.casefold()
            for word in ("quiet", "silent", "sleep", "leise", "flüster")
        )

    def words(value):
        return re.findall(r"[^\W_]+", value.casefold())

    def same_room(source, candidate):
        # Remove only control words. "Wohnzimmer Oben" must never match
        # "Wohnzimmer", even if the upstairs switch is the only one online.
        return words(source) == [
            w for w in words(candidate) if not matches(w) and w not in ("mode", "modus")
        ]

    object_id = climate.split(".", 1)[1]
    ranked = {}
    for state in hass.states.async_all(list(DOMAINS)):
        item = registry.async_get(state.entity_id)
        key = item.translation_key if item and item.translation_key else ""
        if not matches(state.entity_id + " " + state.name + " " + key):
            continue
        candidate = state.entity_id.split(".", 1)[1]
        if owner and owner.device_id and item and item.device_id == owner.device_id:
            mode = any(
                w in ("mode", "modus") or w.endswith("modus")
                for w in words(
                    (state.attributes.get("friendly_name") or "") + " " + key
                )
            )
            rank = (
                0,
                not candidate.startswith(object_id + "_"),
                not same_room(object_id, candidate),
                not mode,
            )
        elif same_room(object_id, candidate) or same_room(device.name, state.name):
            rank = (1,)
        else:
            continue
        ranked.setdefault(rank, []).append(state.entity_id)
    if ranked:
        best = ranked[min(ranked)]
        return {"kind": "switch", "entity": best[0]} if len(best) == 1 else {}
    for kind in ATTR:
        for label in labels(device, kind):
            control = {"kind": kind, "label": label}
            if matches(label) and valid(hass, climate, control):
                return control
    return {}


def read(hass, unit, device=None, switch=None):
    control = unit.get("quiet_control", {})
    kind = control.get("kind")
    if kind not in (*ATTR, "switch"):
        return None
    state = (
        (switch or hass.states.get(control["entity"]))
        if kind == "switch"
        else device or hass.states.get(unit["climate"])
    )
    if (
        not state
        or state.state in ("unknown", "unavailable")
        or state.attributes.get("assumed_state")
        or state.attributes.get("restored")
    ):
        return None
    if kind == "switch":
        return {"on": True, "off": False}.get(state.state)
    current = state.attributes.get(ATTR[kind])
    modes = labels(state, kind)
    if current in modes and control["label"] in modes:
        return current == control["label"]
    return None


def _floor(device, config):
    return lowest_level(
        labels(device, "fan_mode"),
        config.get("fan_min_percent", 20),
        config.get("fan_max_percent", 40),
    )


def fan_label(device, unit, config):
    """Keep the model's percent input constant across a named quiet step."""
    current = device.attributes.get("fan_mode")
    control = unit.get("quiet_control", {})
    if control.get("kind") == "fan_mode" and current == control["label"]:
        return _floor(device, config)
    return current


def service(hass, unit, config, on):
    """Return a service descriptor only for a known adjacent step."""
    control = unit.get("quiet_control", {})
    entity = unit["climate"]
    device = hass.states.get(entity)
    active = read(hass, unit)
    if not device or device.state != "heat" or active is None or active == on:
        return None
    kind = control["kind"]
    if not valid(hass, entity, control):
        return None
    if kind == "switch":
        switch = control["entity"]
        return (
            switch.split(".")[0],
            "turn_on" if on else "turn_off",
            {"entity_id": switch},
        )
    if kind == "fan_mode":
        normal = _floor(device, config)
    else:
        normal = _normal_preset(device, control["label"])
    attr = ATTR[kind]
    if normal is None or (on and device.attributes.get(attr) != normal):
        return None
    return (
        "climate",
        "set_" + attr,
        {"entity_id": entity, attr: control["label"] if on else normal},
    )
