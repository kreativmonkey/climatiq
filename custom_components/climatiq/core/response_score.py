"""Bounded audit of pre-update quarter-hour response predictions."""

from math import isfinite

CATEGORIES = ("setpoint", "fan", "cooling", "energy")
WINDOW = 30 * 86400
MAX_SAMPLES = 512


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


def record(state, result, ts):
    """Append unambiguous measured responses; state stays JSON serializable."""
    if not result or not isinstance(ts, (int, float)) or not isfinite(ts):
        return
    origin, actions = result["origin"], result["actions"]
    elapsed = ts - origin["ts"]
    if not 900 <= elapsed <= 960 or len(origin["units"]) != len(actions):
        return
    rows = state.setdefault("rows", [])
    rows[:] = [r for r in rows if ts - WINDOW <= r[0] <= ts]
    changes = []
    for before, after in zip(origin["units"], actions):
        mode = before["mode"] != after["mode"]
        setpoint = before["setpoint_c"] != after["setpoint_c"]
        fan = before["fan"] != after["fan"]
        changes.append((mode, setpoint, fan))
    active = [i for i, flags in enumerate(changes) if any(flags)]
    category = None
    if len(active) == 1:
        i = active[0]
        mode, setpoint, fan = changes[i]
        if mode and not setpoint and not fan and before_modes_off(actions):
            category = "cooling"
        elif (
            not mode
            and setpoint
            and not fan
            and origin["units"][i]["mode"] == "heat"
            and abs(actions[i]["setpoint_c"] - origin["units"][i]["setpoint_c"]) == 0.5
        ):
            category = "setpoint"
        elif not mode and fan and not setpoint and origin["units"][i]["mode"] == "heat":
            category = "fan"
    candidates = []
    if category in ("setpoint", "fan"):
        candidates.append((active[0], category))
    for i, unit in enumerate(origin["units"]):
        probe = unit.get("temperature") or unit["entity"]
        if actions[i]["mode"] == "off" and all(
            other["mode"] == "off"
            for j, other in enumerate(actions)
            if (origin["units"][j].get("temperature") or other["entity"]) == probe
        ):
            candidates.append((i, "cooling"))
    seen = set()
    for i, kind in candidates:
        unit = origin["units"][i]
        probe = unit.get("temperature") or unit["entity"]
        if (kind, probe) in seen or result["deltas"][i] is None:
            continue
        seen.add((kind, probe))
        actual = result["deltas"][i]
        predicted = result["prediction"]["rooms_c"][i] - unit["room_c"]
        if all(
            isinstance(v, (int, float)) and isfinite(v) for v in (actual, predicted)
        ):
            direction = (
                "up"
                if kind == "setpoint"
                and actions[i]["setpoint_c"] > unit["setpoint_c"]
                or kind == "fan"
                and actions[i]["fan"] > unit["fan"]
                else "down"
            )
            rows.append([ts, kind, probe, actual, predicted, 0.0, direction])
    watts = result.get("power_w")
    predicted_w = result["prediction"].get("power_w")
    initial_w = origin.get("power_w")
    if all(
        isinstance(v, (int, float)) and isfinite(v) and v >= 0
        for v in (watts, predicted_w, initial_w)
    ):
        actual_e, predicted_e, persistence_e = (
            v / 4000 for v in (watts, predicted_w, initial_w)
        )
        rows.append([ts, "energy", "meter", actual_e, predicted_e, persistence_e])
        for row in rows:
            if row[0] == ts and row[1] != "energy" and len(row) == 7:
                row.extend([actual_e, predicted_e, persistence_e])
    del rows[:-MAX_SAMPLES]


def before_modes_off(actions):
    return all(unit["mode"] == "off" for unit in actions)


def summary(state):
    """Return aggregate and probe scores; temperature is K, energy is kWh."""
    output = {}
    for category in CATEGORIES:
        selected = [r for r in state.get("rows", []) if r[1] == category]
        probes = sorted({r[2] for r in selected})
        output[category] = {
            **_metrics([(r[3], r[4], r[5]) for r in selected]),
            "directions": {
                d: _metrics(
                    [(r[3], r[4], r[5]) for r in selected if len(r) > 6 and r[6] == d]
                )
                for d in ("up", "down")
            }
            if category in ("setpoint", "fan")
            else {},
            "zones": {
                p: _metrics([(r[3], r[4], r[5]) for r in selected if r[2] == p])
                for p in probes
            },
        }
        if category != "energy":
            energy_rows = [r for r in selected if len(r) == 10]
            output[category]["energy"] = _metrics(
                [(r[7], r[8], r[9]) for r in energy_rows]
            )
    return output
