"""Learned feedback of what an indoor unit's fan actually does, with no I/O.

An optional sensor per unit (vibration, rpm, fan percent or a text state)
shows the fan's real state. Nothing here knows its unit or scale. For each
unit the learner keeps rolling windows of settled readings per state: ``off``
(unit off), ``idle`` (heating while the unit reports no output) and each
commanded fan level. The settle time after a command is learned from the
readings themselves. Levels whose signatures overlap are merged. A reading is
then classified as off, idle, a (merged) level or unknown, and ``delivered``
says whether the commanded level was reached.

A sensor that repeats every fan-level command at once, with one fixed value
per level, different values for different levels (for three or more numeric
levels an exact linear code of the percentage) and never changes without a
command, is judged an echo: it acknowledges a command but is never evidence of
delivery. Any change without a command is evidence of a real sensor and
blocks this judgement until it has faded over later commands.

State: ``{entity: device}``, JSON-serialisable.
"""

from math import isfinite

SCHEMA = 1
# Design choices, not device properties:
WINDOW = 64  # settled readings kept per state; older behaviour fades out
MIN_SAMPLES = 8  # readings before a state's signature counts
MIN_RUNS = 3  # measured command responses before a settle time counts
MIN_COMMANDS = 5  # command responses before an echo judgement
HISTORY = 16  # settle times, report intervals and echo responses kept
FADE = 1 - 1 / HISTORY  # real-sensor evidence fades per judged command
RUN_CAP = 240  # readings buffered per command response
STALE_REPORTS = 3  # a reading older than this many usual report gaps is stale
MAX_KEYS = 24
MAX_TEXT = 64


def _number(x, lo=-1e9, hi=1e9):
    return type(x) in (float, int) and isfinite(x) and lo <= x <= hi


def _parse(value):
    """A finite number, a normalised text, or None when unavailable."""
    if value is None or isinstance(value, bool):
        return None
    if _number(value):
        return float(value)
    text = str(value).strip()
    if text.casefold() in ("", "unknown", "unavailable", "none"):
        return None
    try:
        number = float(text)
    except ValueError:
        return text.casefold()[:MAX_TEXT]
    return number if isfinite(number) else None


def _new(source):
    return {
        "schema": SCHEMA,
        "source": source,
        "kind": None,
        "states": {},
        "settles": {},
        "intervals": [],
        "echo": [],
        "real": 0.0,
        "context": None,
        "run": None,
        "last": None,
        "seen": None,
        "available": True,
    }


def _valid_value(v, kind):
    if kind == "numeric":
        return _number(v)
    return isinstance(v, str) and len(v) <= MAX_TEXT


def _valid_run(run, kind):
    if run is None:
        return True
    if not isinstance(run, dict):
        return False
    key, readings = run.get("key"), run.get("readings")
    return (
        isinstance(key, list)
        and len(key) == 2
        and isinstance(key[0], str)
        and len(key[0]) <= 16
        and _number(key[1], 0, 100)
        and _number(run.get("since"), 0, 1e11)
        and (run.get("base") is None or _valid_value(run["base"], kind))
        and (run.get("lag") is None or _number(run["lag"], 0, 1e7))
        and type(run.get("streamed")) is bool
        and type(run.get("judged")) is bool
        and all(
            run.get(k) is None or _valid_value(run[k], kind)
            for k in ("response", "value")
        )
        and isinstance(readings, list)
        and len(readings) <= RUN_CAP
        and all(
            isinstance(r, list)
            and len(r) == 3
            and _number(r[0], 0, 1e7)
            and _valid_value(r[1], kind)
            and (r[2] is None or (isinstance(r[2], str) and len(r[2]) <= 8))
            for r in readings
        )
    )


def _valid_device(dev):
    if not isinstance(dev, dict) or dev.get("schema") != SCHEMA:
        return False
    source, kind, states = dev.get("source"), dev.get("kind"), dev.get("states")
    last = dev.get("last")
    return (
        (source is None or (isinstance(source, str) and len(source) <= 256))
        and kind in (None, "numeric", "text")
        and isinstance(states, dict)
        and len(states) <= MAX_KEYS
        and all(
            isinstance(k, str)
            and len(k) <= 8
            and isinstance(v, list)
            and len(v) <= WINDOW
            and all(_valid_value(x, kind) for x in v)
            for k, v in states.items()
        )
        and isinstance(dev.get("intervals"), list)
        and len(dev["intervals"]) <= HISTORY * 2
        and all(_number(x, 0, 1e7) for x in dev["intervals"])
        and isinstance(dev.get("settles"), dict)
        and len(dev["settles"]) <= MAX_KEYS
        and all(
            isinstance(k, str)
            and len(k) <= 8
            and isinstance(v, list)
            and len(v) <= HISTORY
            and all(_number(x, 0, 1e7) for x in v)
            for k, v in dev["settles"].items()
        )
        and isinstance(dev.get("echo"), list)
        and len(dev["echo"]) <= HISTORY
        and all(
            isinstance(x, list)
            and len(x) == 3
            and _number(x[0], 1, 100)
            and (x[1] is None or _number(x[1], 0, 1e7))
            and (x[2] is None or _valid_value(x[2], kind))
            for x in dev["echo"]
        )
        and _number(dev.get("real"), 0, HISTORY)
        and dev.get("context") in (None, "active", "idle")
        and _valid_run(dev.get("run"), kind)
        and (
            last is None
            or (
                isinstance(last, list)
                and len(last) == 2
                and _number(last[0], 0, 1e11)
                and _valid_value(last[1], kind)
            )
        )
        and (dev.get("seen") is None or _number(dev["seen"], 0, 1e11))
        and type(dev.get("available")) is bool
    )


def valid_state(state):
    return isinstance(state, dict) and all(
        isinstance(k, str) and _valid_device(v) for k, v in state.items()
    )


def restore(state):
    """Keep each valid device record from a stored state, drop the rest."""
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(k, str) and _valid_device(v)}


def _device(state, entity):
    dev = state.get(entity) if isinstance(state, dict) else None
    return dev if _valid_device(dev) else None


def _quantile(values, q):
    ordered = sorted(values)
    pos = q * (len(ordered) - 1)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def _state_key(mode, level, context):
    if mode == "off":
        return "off"
    if mode != "heat":
        return None
    if context == "idle":
        return "idle"
    return str(int(level)) if level else None


def _target(key):
    """Settle times are learned per commanded target: a level, or off."""
    return "off" if key[0] == "off" else str(key[1]) if key[0] == "heat" else None


def _settle_s(dev, key):
    """Learned time after a command until the feedback settles, else None.

    The median of this target's own responses (a fan spinning up to a high
    level takes longer), else of all responses while the target has too few.
    """
    own = dev["settles"].get(_target(key)) or []
    if len(own) >= MIN_RUNS:
        return round(_quantile(own, 0.5), 1)
    pooled = [x for v in dev["settles"].values() for x in v]
    if len(pooled) < MIN_RUNS:
        return None
    return round(_quantile(pooled, 0.5), 1)


def _cadence(dev):
    """Median and upper report gap of this sensor, else None."""
    gaps = dev["intervals"]
    if len(gaps) < MIN_RUNS:
        return None
    return _quantile(gaps, 0.5), _quantile(gaps, 0.9)


def _signature(dev, key):
    values = dev["states"].get(key) or []
    if len(values) < MIN_SAMPLES:
        return None
    if dev["kind"] == "numeric":
        return {
            "n": len(values),
            "q10": round(_quantile(values, 0.1), 4),
            "q50": round(_quantile(values, 0.5), 4),
            "q90": round(_quantile(values, 0.9), 4),
        }
    counts = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    top = max(sorted(counts), key=lambda v: counts[v])
    return {
        "n": len(values),
        "value": top,
        "share": round(counts[top] / len(values), 3),
    }


def _signatures(dev):
    return {
        k: s
        for k in sorted(dev["states"], key=_order)
        if (s := _signature(dev, k)) is not None
    }


def _alike(a, b, kind):
    if kind == "numeric":
        return b["q10"] <= a["q50"] <= b["q90"] or a["q10"] <= b["q50"] <= a["q90"]
    return a["value"] == b["value"]


def _groups(sigs, kind):
    """Connected sets of states whose signatures cannot be told apart."""
    groups = []
    for key in sigs:
        merged = [g for g in groups if any(_alike(sigs[key], sigs[o], kind) for o in g)]
        for g in merged:
            groups.remove(g)
        groups.append(sorted({key, *(k for g in merged for k in g)}, key=_order))
    return sorted(groups, key=lambda g: _order(g[0]))


def _order(key):
    return (0, int(key), "") if key.isdigit() else (1, 0, key)


def _label(group):
    levels = sorted(int(k) for k in group if k.isdigit())
    special = [k for k in group if not k.isdigit()]
    if levels and not special:
        return "level", levels
    if len(special) == 1 and not levels:
        return special[0], None
    return "unknown", None


def _distance(sig, value):
    """0 inside the signature's band, else outside distance in band widths."""
    if sig["q10"] <= value <= sig["q90"]:
        return 0.0
    width = max(sig["q90"] - sig["q10"], abs(sig["q50"]) * 1e-9, 1e-12)
    edge = sig["q10"] if value < sig["q10"] else sig["q90"]
    return abs(value - edge) / width


def _candidates(dev, sigs, groups, value):
    """Indices of the groups a reading fits: inside a band, else near one."""
    if dev["kind"] != "numeric":
        return [
            i for i, g in enumerate(groups) if any(sigs[k]["value"] == value for k in g)
        ]
    scores = [
        (min(_distance(sigs[k], value) for k in g), i) for i, g in enumerate(groups)
    ]
    inside = [i for d, i in scores if d == 0]
    return inside or [i for d, i in scores if d <= 1]


def _classify(dev, sigs, groups, value):
    """(actual, levels) for one reading."""
    hits = _candidates(dev, sigs, groups, value)
    if len(hits) == 1:
        return _label(groups[hits[0]])
    if hits or dev["kind"] != "numeric":
        return "unknown", None
    levels = [sigs[k] for k in sigs if k.isdigit()]
    off = sigs.get("off")
    # Below every level learned for heating: crawling, or off below the off band.
    if levels and value < min(s["q10"] for s in levels):
        if off is not None and value < off["q10"]:
            return "off", None
        if off is None or value > off["q90"]:
            return "idle", None
    return "unknown", None


def _plausible(dev, key, value, previous):
    """Whether a reading may join a level's learned signature.

    A level without a signature yet learns what it shows, so levels the
    sensor cannot tell apart end up merged. Once a level has a signature, a
    reading must be steady (within the level's own learned spread of the
    previous reading, so a fan still speeding up or slowing down does not
    widen it) and must not show another state instead (the fan did not
    deliver). A steady new plateau is learned, so the signature follows a
    lasting change.
    """
    if not key.isdigit():
        return True
    sigs = _signatures(dev)
    if key not in sigs:
        return True
    own = sigs[key]
    if previous is None:
        return False
    if dev["kind"] == "numeric":
        if abs(value - previous) > own["q90"] - own["q10"]:
            return False
    elif value != previous:
        return False
    if len(sigs) < 2:
        return True
    groups = _groups(sigs, dev["kind"])
    hits = _candidates(dev, sigs, groups, value)
    if hits:
        return any(key in groups[i] for i in hits)
    return _classify(dev, sigs, groups, value)[0] not in ("off", "idle")


def _add(dev, key, value, previous=None):
    if key is None or not _plausible(dev, key, value, previous):
        return
    if key not in dev["states"] and len(dev["states"]) >= MAX_KEYS:
        return
    window = dev["states"].setdefault(key, [])
    window.append(value)
    del window[:-WINDOW]


def _run_settle(dev, readings):
    """Offset after which this command response stayed on its final plateau.

    Only the final contiguous stretch of one state counts. A response whose
    state changed in between (compressor started) measures no settle time.
    """
    final = readings[-1][2]
    segment = len(readings)
    while segment > 0 and readings[segment - 1][2] == final:
        segment -= 1
    if segment != 0 or len(readings) < 3:
        return None
    tail = [r[1] for r in readings[-max(2, len(readings) // 3) :]]
    if dev["kind"] == "numeric":
        low, high = _quantile(tail, 0.1), _quantile(tail, 0.9)
        pad = (high - low) / 2
        inside = [low - pad <= r[1] <= high + pad for r in readings]
    else:
        allowed = set(tail)
        inside = [r[1] in allowed for r in readings]
    first = len(readings)
    while first > 0 and inside[first - 1]:
        first -= 1
    return readings[min(first, len(readings) - 1)][0]


def _close(dev, run):
    readings = run["readings"]
    if readings:
        settle = _run_settle(dev, readings)
        target = _target(run["key"])
        if settle is not None and target is not None:
            if target in dev["settles"] or len(dev["settles"]) < MAX_KEYS:
                history = dev["settles"].get(target, []) + [settle]
                dev["settles"][target] = history[-HISTORY:]
        if not run["streamed"]:
            limit = settle if settle is not None else _settle_s(dev, run["key"])
            if limit is not None:
                previous = None
                for offset, value, key in readings:
                    if offset >= limit:
                        _add(dev, key, value, previous)
                    previous = value
    if not run["judged"]:
        return
    # A fan-level command while heating: its level, lag and first new value.
    response = [run["key"][1], run["lag"], run["response"]]
    dev["echo"] = (dev["echo"] + [response])[-HISTORY:]
    dev["real"] = round(dev["real"] * FADE, 6)


def _affine(mapping):
    """The values are an exact linear code of the levels (percent, step, byte),
    allowing integer rounding when every value is a whole number."""
    levels = sorted(mapping)
    (l0, v0), (l1, v1) = (
        (levels[0], mapping[levels[0]]),
        (levels[-1], mapping[levels[-1]]),
    )
    slope = (v1 - v0) / (l1 - l0)
    whole = all(float(v).is_integer() for v in mapping.values())
    for level in levels:
        error = abs(v0 + slope * (level - l0) - mapping[level])
        if error > (0.5 if whole else 1e-6 * max(1.0, abs(mapping[level]))):
            return False
    return True


def _echo(dev):
    """Whether the sensor only repeats the commanded fan level.

    Every judged command was answered at once (within half the sensor's usual
    report gap), each level always with the same value and different levels
    with different values. Three or more numeric levels must follow an exact
    linear code of the percentage. No recent change without a command.
    """
    cadence = _cadence(dev)
    responses = dev["echo"]
    if cadence is None or len(responses) < MIN_COMMANDS or dev["real"] >= 0.5:
        return False
    mapping = {}
    for level, lag, value in responses:
        if lag is None or value is None or lag >= cadence[0] / 2:
            return False
        if mapping.setdefault(level, value) != value:
            return False
    values = list(mapping.values())
    if len(mapping) < 2 or len(set(values)) != len(values):
        return False
    return dev["kind"] != "numeric" or len(mapping) < 3 or _affine(mapping)


def observe(
    state,
    entity,
    *,
    source,
    value,
    reported_ts,
    now_ts,
    mode,
    level,
    command_ts=None,
    context=None,
):
    """Add the feedback sensor's current reading for one unit.

    ``value``: the raw sensor state. ``reported_ts``: when the sensor last
    reported it; a repeated report is ignored. ``mode``/``level``: the unit's
    current mode and commanded fan level in percent (0 when unknown).
    ``command_ts``: when those settings changed, if known; otherwise the
    previous observation bounds it. ``context``: ``"active"``/``"idle"`` when
    the unit's own output activity is known, else None.
    """
    dev = _device(state, entity)
    if dev is None or dev["source"] != source:
        dev = state[entity] = _new(source)
    level = int(level) if _number(level, 0, 100) else 0
    key = [mode if isinstance(mode, str) else "", level if mode == "heat" else 0]
    key[0] = key[0][:16]
    run = dev["run"]
    if run is None or run["key"] != key:
        previous = run["key"] if run is not None else None
        if run is not None:
            _close(dev, run)
        # The unit's own report of the change, when it falls since the last look.
        seen = dev["seen"]
        since = (
            command_ts
            if _number(command_ts, 0, now_ts) and (seen is None or command_ts >= seen)
            else seen
            if seen is not None
            else now_ts
        )
        run = dev["run"] = {
            "key": key,
            "since": since,
            "base": dev["last"][1] if dev["last"] else None,
            "lag": None,
            "response": None,
            "value": None,
            "streamed": _settle_s(dev, key) is not None,
            # Only a change between two known fan levels while heating tests
            # for an echo. Off or an unknown level leaves a speed report as is.
            "judged": bool(
                previous
                and previous[0] == key[0] == "heat"
                and previous[1]
                and key[1]
                and previous[1] != key[1]
            ),
            "readings": [],
        }
    dev["seen"] = now_ts
    reading = _parse(value)
    if reading is None:
        dev["available"] = False
        return
    dev["available"] = True
    kind = "numeric" if isinstance(reading, float) else "text"
    if dev["kind"] is None:
        dev["kind"] = kind
    if kind != dev["kind"] or not _number(reported_ts, 0, 1e11):
        return
    if dev["last"] and reported_ts <= dev["last"][0]:
        return
    if dev["last"]:
        gap = reported_ts - dev["last"][0]
        dev["intervals"] = (dev["intervals"] + [round(gap, 3)])[-HISTORY * 2 :]
    dev["last"] = [reported_ts, reading]
    offset = reported_ts - run["since"]
    if offset < 0:
        # Reported before the command: still the old state.
        run["base"] = reading
        return
    if run["lag"] is None and reading != run["base"]:
        run["lag"] = round(offset, 3)
        run["response"] = reading
    elif run["lag"] is not None and reading != run["value"]:
        # A second change without a new command: a real sensor.
        dev["real"] = min(HISTORY, dev["real"] + 1)
    run["value"] = reading
    dev["context"] = context if context in ("active", "idle") else None
    target = _state_key(mode, level, context)
    if run["streamed"] and offset >= _settle_s(dev, key):
        previous = run["readings"][-1][1] if run["readings"] else None
        _add(dev, target, reading, previous)
    if len(run["readings"]) < RUN_CAP:
        run["readings"].append([round(offset, 3), reading, target])


def _status(dev, sigs, groups):
    if dev["last"] is None:
        return "collecting", "no_reading"
    if not dev["available"]:
        return "unavailable", "sensor_unavailable"
    if _echo(dev):
        return "echo", "follows_command"
    if len(sigs) < 2:
        return "collecting", "signatures"
    if len(groups) < 2:
        return "unusable", "no_distinction"
    return "measured", None


def assess(state, entity, *, now_ts):
    """Status, classified actual fan state and delivery for one unit."""
    dev = _device(state, entity)
    if dev is None:
        return {
            "status": "collecting",
            "reason": "no_reading",
            "actual": "unknown",
            "delivered": None,
        }
    sigs = _signatures(dev)
    groups = _groups(sigs, dev["kind"])
    status, reason = _status(dev, sigs, groups)
    run = dev["run"] or {}
    mode, commanded = (run.get("key") or ["", 0])[:2]
    settle = _settle_s(dev, [mode, commanded])
    out = {
        "status": status,
        "reason": reason,
        "kind": dev["kind"],
        "actual": "unknown",
        "levels": None,
        "mode": mode or None,
        "commanded": commanded or None,
        "delivered": None,
        "settle_s": settle,
        "context": dev["context"],
        "signatures": sigs,
        "groups": [[int(k) if k.isdigit() else k for k in g] for g in groups],
    }
    if dev["last"]:
        out["value"] = dev["last"][1]
        out["reported_age_s"] = round(max(0.0, now_ts - dev["last"][0]), 1)
    if status == "echo":
        out["acknowledged"] = run.get("lag") is not None
        return out
    if status != "measured":
        return out
    reported, value = dev["last"]
    cadence = _cadence(dev)
    if cadence and now_ts - reported > STALE_REPORTS * max(cadence[1], 1.0):
        out["reason"] = "stale"
        return out
    if settle is None or reported - run["since"] < settle:
        out["reason"] = "settling"
        return out
    actual, levels = _classify(dev, sigs, groups, value)
    out.update(actual=actual, levels=levels)
    if mode == "heat" and commanded:
        if actual in ("off", "idle"):
            out["delivered"] = False
        elif actual == "level":
            out["delivered"] = max(levels) >= commanded
    return out


def delivered(state, entity, now_ts):
    """True/False from usable feedback that the commanded level runs, else None."""
    return assess(state, entity, now_ts=now_ts)["delivered"]


def activity(state, entity, now_ts):
    """True when usable feedback shows the fan delivering, False when it
    idles or is off while heating, else None."""
    out = assess(state, entity, now_ts=now_ts)
    if out["status"] != "measured" or out["mode"] != "heat":
        return None
    if out["actual"] == "level":
        return True
    if out["actual"] in ("off", "idle"):
        return False
    return None
