"""Bounded audit of pre-update quarter-hour response predictions."""

from math import isfinite

CATEGORIES = ("setpoint", "fan", "heating", "cooling", "energy")
WINDOW = 30 * 86400
MAX_INTERVALS = 96
HEATING_WINDOW = 7 * 86400
MIN_HEATING_QUARTERS = 96
MIN_ROOM_QUARTERS = 24


def _metrics(rows):
    n = len(rows)
    if not n:
        return dict(
            samples=0,
            mae=None,
            persistence_mae=None,
            skill_pct=None,
            bias=None,
            actual_change=None,
            predicted_change=None,
        )
    mae = sum(abs(r[1] - r[0]) for r in rows) / n
    baseline = sum(abs(r[0] - r[2]) for r in rows) / n
    return dict(
        samples=n,
        mae=mae,
        persistence_mae=baseline,
        skill_pct=100 * (1 - mae / baseline) if baseline else None,
        bias=sum(r[1] - r[0] for r in rows) / n,
        actual_change=sum(r[0] for r in rows) / n,
        predicted_change=sum(r[1] for r in rows) / n,
    )


def expire(state, now):
    """Keep rare interventions independent of frequent idle measurements."""
    changed = False
    for kind in CATEGORIES:
        rows = state.get(kind, [])
        start = now - (HEATING_WINDOW if kind == "heating" else WINDOW)
        if rows and (rows[0]["end"] < start or rows[-1]["end"] > now):
            state[kind] = [r for r in rows if start <= r["end"] <= now]
            changed = True
    return changed


def _change(before, after):
    """At most one isolated change on a continuously heating emitter."""
    changes = [
        (i, key)
        for i, (old, new) in enumerate(zip(before, after, strict=True))
        for key in ("mode", "setpoint_c", "fan")
        if old[key] != new[key]
    ]
    if len(changes) != 1:
        return None
    i, key = changes[0]
    old, new = before[i], after[i]
    if old["mode"] != "heat" or new["mode"] != "heat":
        return None
    if key == "setpoint_c" and abs(new[key] - old[key]) == 0.5:
        kind = "setpoint"
    elif key == "fan" and min(old[key], new[key]) > 0:
        # A zero represents unspecified/automatic, not the lowest speed.
        kind = "fan"
    else:
        return None
    return i, kind, "up" if new[key] > old[key] else "down"


def record(state, result, ts):
    """One plant reading and one delta per distinct room, never per head."""
    origin, actions = result["origin"], result["actions"]
    before = origin["units"]
    elapsed = ts - origin["ts"]
    if not 900 <= elapsed <= 960 or len(actions) != len(before):
        return
    watts = (
        result.get("power_w"),
        result["prediction"].get("power_w"),
        origin.get("power_w"),
    )
    # Average power is already integrated over the actual poll interval.
    # Convert all three to the equivalent consumption over exactly 15 minutes.
    energy = None
    if all(type(v) in (float, int) and 0 <= v <= 50000 for v in watts):
        energy = [v / 4000 for v in watts]

    def append(kind, values, direction=None):
        rows = state.setdefault(kind, [])
        if rows and rows[-1]["end"] >= ts:
            return
        rows.append(dict(end=ts, values=values, direction=direction, energy=energy))
        limit = HEATING_WINDOW // 900 if kind == "heating" else MAX_INTERVALS
        del rows[:-limit]

    if energy is not None:
        append("energy", {})
    probes = [u.get("temperature") or u["entity"] for u in before]
    heated_probes = {
        probe
        for probe, action in zip(probes, actions, strict=True)
        if action["mode"] == "heat"
    }
    changes = _change(before, actions)
    heating, cooling = {}, {}
    for i, probe in enumerate(probes):
        actual = result["deltas"][i]
        predicted = result["prediction"]["rooms_c"][i] - before[i]["room_c"]
        if not all(
            type(v) in (float, int) and isfinite(v) for v in (actual, predicted)
        ):
            continue
        values = [actual, predicted, 0.0]
        if probe in heated_probes:
            heating[probe] = values
        else:
            cooling[probe] = values
        if changes and changes[0] == i:
            append(changes[1], {probe: values}, changes[2])
    if heating and energy is not None:
        append("heating", heating)
    if cooling:
        append("cooling", cooling)


def summary(state):
    """MAE and bias in K for room changes, kWh for whole-plant electricity."""
    output = {}
    for kind in CATEGORIES:
        rows = state.get(kind, [])
        energy = _metrics([r["energy"] for r in rows if r["energy"] is not None])
        if kind == "energy":
            output[kind] = {**energy, "zones": {}}
            continue
        values = [
            (probe, val, r["direction"])
            for r in rows
            for probe, val in r["values"].items()
        ]
        output[kind] = {
            **_metrics([v for _, v, _ in values]),
            "energy": energy,
            "zones": {
                probe: _metrics([v for p, v, _ in values if p == probe])
                for probe in sorted({p for p, _, _ in values})
            },
        }
        if kind in ("setpoint", "fan"):
            output[kind]["directions"] = {
                d: _metrics([v for _, v, direction in values if direction == d])
                for d in ("up", "down")
            }
    return output


def day_accuracy(state, now):
    """Count paired quarters once per plant and score each distinct thermometer."""
    report = dict(
        day_horizon_samples=0,
        day_temperature_bias_k=None,
        day_energy_bias_kwh=None,
        day_worst_room=None,
        day_worst_room_bias_k=None,
    )
    try:
        rows = [
            row
            for row in state.get("heating", ())
            if now - HEATING_WINDOW <= row["end"] <= now
            and row["energy"] is not None
            and row["values"]
        ]
        errors = {}
        for row in rows:
            for probe, (actual, predicted, _) in row["values"].items():
                errors.setdefault(probe, []).append(predicted - actual)
        # Round away floating point noise at the inclusive bias limits.
        biases = {
            probe: round(sum(values) / len(values), 12)
            for probe, values in errors.items()
            if len(values) >= MIN_ROOM_QUARTERS
        }
        worst = min(biases, key=lambda p: (-abs(biases[p]), p), default=None)
        if rows:
            report.update(
                day_horizon_samples=len(rows),
                day_temperature_bias_k=round(
                    sum(map(sum, errors.values())) / sum(map(len, errors.values())), 12
                ),
                day_worst_room=worst,
                day_worst_room_bias_k=biases.get(worst),
                day_energy_bias_kwh=round(
                    _metrics([row["energy"] for row in rows])["bias"], 12
                ),
            )
        if len(rows) < MIN_HEATING_QUARTERS:
            reason = "insufficient_history"
        elif (
            not max(abs(report["day_temperature_bias_k"]), abs(biases.get(worst, 0.0)))
            <= 0.015
        ):
            reason = "temperature_bias"
        elif not abs(report["day_energy_bias_kwh"]) <= 0.01:
            reason = "energy_bias"
        else:
            reason = "validated"
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        reason = "invalid_history"
    return {**report, "day_horizon_reason": reason}
