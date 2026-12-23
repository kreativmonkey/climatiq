"""Pure heating preview for one outdoor unit, with no executor or learned state."""

import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

if __package__:
    from .room_regulator import (
        RegulatorConfig,
        RoomInput,
        RoomState,
        RoomTarget,
        regulate,
    )
else:
    from room_regulator import (
        RegulatorConfig,
        RoomInput,
        RoomState,
        RoomTarget,
        regulate,
    )

MAX_UNITS = 256
MAX_SAMPLES = 512
# Relative sample ages make previews independent of the wall clock.
NOW = datetime(2000, 1, 1, tzinfo=timezone.utc)
FIELDS = {
    "min_c",
    "max_c",
    "mode",
    "samples",
    "setpoint_c",
    "device_min_c",
    "device_max_c",
    "step_c",
}


def _number(value, nullable=False):
    if value is None and nullable:
        return None
    if type(value) not in (float, int):
        raise ValueError
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def _temperature(value, nullable=False):
    value = _number(value, nullable)
    if value is not None and not -273.15 <= value <= 1000:
        raise ValueError
    return value


def _unit(raw):
    if type(raw) is not dict or set(raw) != FIELDS:
        raise ValueError
    unit = {
        key: _temperature(raw[key], key not in ("min_c", "max_c"))
        for key in ("min_c", "max_c", "setpoint_c", "device_min_c", "device_max_c")
    }
    if unit["min_c"] >= unit["max_c"]:
        raise ValueError
    if type(raw["mode"]) is not str or raw["mode"] not in ("heat", "off", "other"):
        raise ValueError
    unit["mode"] = raw["mode"]
    unit["step_c"] = _number(raw["step_c"], True)
    if unit["step_c"] is not None and not 0 < unit["step_c"] <= 1000:
        raise ValueError
    low, high = unit["device_min_c"], unit["device_max_c"]
    if low is not None and high is not None and low >= high:
        raise ValueError
    samples = raw["samples"]
    if type(samples) is not list or len(samples) > MAX_SAMPLES:
        raise ValueError
    seen = set()
    points = []
    for pair in samples:
        if type(pair) is not list or len(pair) != 2:
            raise ValueError
        age, temp = _number(pair[0]), _temperature(pair[1])
        # Bound datetime arithmetic, and reject ambiguous same-age readings.
        if not 0 <= age <= 365 * 86400 or age in seen:
            raise ValueError
        seen.add(age)
        points.append((NOW - timedelta(seconds=age), temp))
    unit["samples"] = tuple(sorted(points))
    return unit


def _result(reason, setpoint=None):
    return {"reason": reason, "setpoint_c": setpoint}


def _preview_unit(unit, outdoor):
    low, high, step = (unit[key] for key in ("device_min_c", "device_max_c", "step_c"))
    if low is None or high is None or step is None:
        return _result("missing_device_data")
    if max(16, low) > min(30, high):
        return _result("invalid_grid")
    if high - low < step:
        return _result("no_setpoint_in_range")
    ticks = (high - low) / step
    if not math.isfinite(ticks) or ticks > 1e9:
        return _result("invalid_grid")
    target = (unit["min_c"] + unit["max_c"]) / 2
    # Translate temperatures so the regulator's zero-based grid starts at the
    # device minimum. Temperature differences and all control thresholds stay °C.
    cfg = RegulatorConfig(
        step_c=step, grid_c=step, hold_low_k=target - low, hold_high_k=high - target
    )
    inp = RoomInput(
        now=NOW,
        temps=tuple((at, temp - low) for at, temp in unit["samples"]),
        outdoor_c=outdoor,
        setpoint_c=None if unit["setpoint_c"] is None else unit["setpoint_c"] - low,
        heating=unit["mode"] == "heat",
        fan_level=None,
        clamp=(max(16, low) - low, min(30, high) - low),
        fan_levels=1,
        max_fan_level=1,
        learning_allowed=False,
        damp_until=None,
    )
    decision, _ = regulate(
        cfg,
        RoomTarget(
            target_c=target - low,
            floor_c=unit["min_c"] - low,
            hvac="heat",
            fan_policy="fixed:1",
        ),
        inp,
        # A snapshot cannot accumulate votes. Assume prior agreement only
        # for increases so reductions retain their usual safeguards.
        RoomState(pending_direction="up", pending_count=cfg.confirm_evals - 1),
    )
    if (
        decision.reason == "stale_sensor"
        or decision.hvac != "heat"
        or decision.setpoint_c is None
    ):
        return _result(decision.reason)
    value = decision.setpoint_c + low
    index = round(decision.setpoint_c / step)
    # Decimal reconstruction avoids advertising floating point grid artefacts.
    snapped = float(Decimal(str(low)) + index * Decimal(str(step)))
    if (
        not math.isfinite(value)
        or not max(16, low) <= snapped <= min(30, high)
        or abs(value - snapped) > min(1e-7, step * 1e-7)
    ):
        return _result("invalid_grid")
    return _result(decision.reason, snapped)


def preview(data):
    """Validate the entire group before returning proposals in input order."""
    if type(data) is not dict or set(data) != {"outdoor_c", "units"}:
        raise ValueError
    outdoor = _temperature(data["outdoor_c"], True)
    if type(data["units"]) is not list or not 1 <= len(data["units"]) <= MAX_UNITS:
        raise ValueError
    units = [_unit(raw) for raw in data["units"]]
    if any(unit["mode"] == "other" for unit in units):
        return {"units": [_result("mode_conflict") for _ in units]}
    return {"units": [_preview_unit(unit, outdoor) for unit in units]}
