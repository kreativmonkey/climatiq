"""Stateless, relative-age heating plan for one outdoor unit; no HA access."""

import re
from decimal import Decimal

from ac_optimizer.appdaemon_app.room_regulator import trend_k_per_min

if __package__:
    from .preview import MAX_UNITS, NOW, _temperature, _unit
else:
    from preview import MAX_UNITS, NOW, _temperature, _unit


def _direction(unit):
    """Require two recent distinct reports and no already recovering trend."""
    ages = unit["sample_ages"]
    if len(ages) < 2 or ages[-1] > 300:
        return 0
    samples = tuple(
        point for point, age in zip(unit["samples"], ages, strict=True) if age <= 600
    )
    if len(samples) < 2 or len({at for at, _ in samples}) != len(samples):
        return 0
    # A sensor reporting every 30 s must still be able to confirm a deviation.
    # Require every report since the comparison point to be on the same side.
    recent = ages[-len(samples) :]
    start = next(
        (i for i in reversed(range(len(recent) - 1)) if recent[i] - recent[-1] >= 60),
        None,
    )
    if start is None:
        return 0
    values = [value for _, value in samples[start:]]
    before, last = values[-2:]
    slope = trend_k_per_min(samples, NOW, 10)
    if slope is None:
        return 0
    if max(values) < unit["min_c"] and last <= before and slope <= 0:
        return 1
    if min(values) > unit["max_c"] and last >= before and slope >= 0:
        return -1
    return 0


def _command(index, unit, direction):
    """Check the local plan against fresh observations, device grid and bounds."""
    if unit["blocked"] or unit["mode"] != "heat" or direction not in (-1, 1):
        return None
    if direction != _direction(unit) or not 16 <= unit["min_c"] < unit["max_c"] <= 28:
        return None
    low, high, current, step = (
        unit[key] for key in ("device_min_c", "device_max_c", "setpoint_c", "step_c")
    )
    if None in (low, high, current, step) or step not in (0.5, 1.0):
        return None
    if not max(16, low) <= current <= min(30, high):
        return None
    low, current, step = (Decimal(str(value)) for value in (low, current, step))
    if (current - low) % step:
        return None
    proposed = current + direction * step
    if not max(Decimal(16), low) <= proposed <= min(Decimal(30), Decimal(str(high))):
        return None
    if (direction > 0 and proposed > Decimal(str(unit["max_c"]))) or (
        direction < 0 and proposed < Decimal(str(unit["min_c"]))
    ):
        return None
    return {"index": index, "from_c": float(current), "to_c": float(proposed)}


def control(data):
    """Validate the whole plant before selecting at most one checked command.

    Ages are relative seconds, not timestamps. request_id is only echoed; no
    identifiers, clock, command execution or mutable controller state are used.
    The caller owns confirmation, pause/lock status, elapsed time and execution.
    """
    if type(data) is not dict or set(data) != {"request_id", "outdoor_c", "units"}:
        raise ValueError
    request_id = data["request_id"]
    if (
        type(request_id) is not str
        or re.fullmatch(r"[0-9a-fA-F]{32}", request_id) is None
    ):
        raise ValueError
    try:
        _temperature(data["outdoor_c"], True)
    except OverflowError as exc:
        raise ValueError from exc
    raw_units = data["units"]
    if type(raw_units) is not list or not 1 <= len(raw_units) <= MAX_UNITS:
        raise ValueError
    units = []
    for raw in raw_units:
        if type(raw) is not dict or type(raw.get("blocked")) is not bool:
            raise ValueError
        try:
            unit = _unit({key: value for key, value in raw.items() if key != "blocked"})
        except OverflowError as exc:
            raise ValueError from exc
        units.append(
            {
                **unit,
                "blocked": raw["blocked"],
                "sample_ages": sorted(
                    (float(pair[0]) for pair in raw["samples"]), reverse=True
                ),
            }
        )
    result = {"request_id": request_id, "command": None}
    if any(unit["mode"] not in ("heat", "off") for unit in units):
        return result
    # Pick the largest confirmed deviation. Use configuration order only for ties.
    candidates = []
    for index, unit in enumerate(units):
        if unit["blocked"] or unit["mode"] != "heat" or not unit["samples"]:
            continue
        latest = unit["samples"][-1][1]
        if latest < unit["min_c"]:
            candidates.append((unit["min_c"] - latest, index, 1))
        elif latest > unit["max_c"]:
            candidates.append((latest - unit["max_c"], index, -1))
    for _, index, direction in sorted(candidates, key=lambda item: -item[0]):
        command = _command(index, units[index], direction)
        if command is not None:
            result["command"] = command
            break
    return result
