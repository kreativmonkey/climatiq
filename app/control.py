"""Stateless, relative-age heating plan for one outdoor unit; no HA access."""

import re
from decimal import ROUND_CEILING, Decimal

if __package__:
    from . import cadence
    from .room_regulator import trend_k_per_min
    from .preview import MAX_UNITS, NOW, _number, _temperature, _unit
else:
    import cadence
    from room_regulator import trend_k_per_min
    from preview import MAX_UNITS, NOW, _number, _temperature, _unit


def _fresh(unit):
    ages = unit["sample_ages"]
    return bool(ages) and ages[-1] <= cadence.fresh_s(unit.get("report_interval"))


def _direction(unit):
    """Use attested carry or require confirmed fresh, nonrecovering evidence."""
    if unit.get("last_known"):
        # HA attests this real report may be carried forward. Infer no trend
        # and do not manufacture a fresh sample or a second observation.
        latest = unit["samples"][-1][1]
        return 1 if latest < unit["min_c"] else -1 if latest > unit["max_c"] else 0
    ages = unit["sample_ages"]
    if len(ages) < 2 or not _fresh(unit):
        return 0
    window = cadence.window_s(unit.get("report_interval")) + unit.get("bridge", 0)
    samples = tuple(
        point
        for point, age in zip(unit["samples"], ages, strict=True)
        if age - ages[-1] <= window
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
    slope = trend_k_per_min(samples, NOW, window / 60)
    if slope is None:
        return 0
    if max(values) < unit["min_c"] and last <= before and slope <= 0:
        return 1
    if min(values) > unit["max_c"] and last >= before and slope >= 0:
        return -1
    if (
        unit.get("full_range")
        and unit["mode"] == "heat"
        and unit["setpoint_c"] is not None
        and unit["setpoint_c"] < unit["min_c"] <= last
        and max(values) < (unit["min_c"] + unit["max_c"]) / 2
        and last < before
        and slope < 0
    ):
        return 1
    return 0


def _persistent_deviation(unit, direction):
    """Confirm two contiguous report intervals and five minutes of deviation.

    Gaps are measured against the sensor's cadence; _direction separately
    checks freshness and the recent trend.
    """
    ages, interval = unit["sample_ages"], unit.get("report_interval")
    for count, i in enumerate(cadence.run(ages, interval, unit.get("bridge", 0) > 0)):
        value = unit["samples"][i][1]
        if not (value < unit["min_c"] if direction > 0 else value > unit["max_c"]):
            return False
        if cadence.covered(ages[i] - ages[-1], count, interval, cadence.TREND_SPAN_S):
            return True
    return False


def _allowed_target(unit, target):
    current = unit["setpoint_c"]
    head = unit.get("head_c")
    if not unit.get("full_range"):
        return target <= unit["max_c"] if target > current else target >= unit["min_c"]
    if head is None:
        return True
    if target < current:
        return current > head - 1
    # In-band recovery should stop once the head can maintain its temperature.
    if current < unit["min_c"] <= unit["samples"][-1][1]:
        return target <= head
    return True


def _command(index, unit, direction):
    """Check the local plan against permitted evidence, device grid and bounds."""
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
    if not _allowed_target(unit, float(proposed)):
        return None
    return {"index": index, "from_c": float(current), "to_c": float(proposed)}


def _heat_start_command(index, unit):
    """Allow one explicitly approved, cold-start heat step."""
    if (
        unit["blocked"]
        or unit["mode"] != "off"
        or not unit.get("allow_heat_start", False)
        or _direction(unit) != 1
        or not _persistent_deviation(unit, 1)
        or not 16 <= unit["min_c"] < unit["max_c"] <= 28
    ):
        return None
    low, high, current, step = (
        unit[key] for key in ("device_min_c", "device_max_c", "setpoint_c", "step_c")
    )
    if None in (low, high, current, step) or step not in (0.5, 1.0):
        return None
    if not max(16, low) <= current <= min(30, high):
        return None
    low, high, current, step = (
        Decimal(str(value)) for value in (low, high, current, step)
    )
    if (current - low) % step:
        return None
    midpoint = (Decimal(str(unit["min_c"])) + Decimal(str(unit["max_c"]))) / 2
    steps = ((midpoint - low) / step).to_integral_value(rounding=ROUND_CEILING)
    target = low + steps * step
    if (
        not max(Decimal(16), low)
        <= target
        <= min(Decimal(30), high, Decimal(str(unit["max_c"])))
    ):
        return None
    return {
        "index": index,
        "from_c": float(current),
        "to_c": float(target),
        "hvac_mode": "heat",
    }


def _economic_command(index, unit):
    """Relay one attested half-degree move; never infer ownership or prices.

    HA must attest fresh external samples and, for return, that current-0.5
    is the owned pre-advance baseline. A stateless string cannot prove either.
    """
    action = unit.get("economic_step")
    if (
        action not in ("advance", "return")
        or unit["blocked"]
        or unit["mode"] != "heat"
        or unit["step_c"] != 0.5
        or unit.get("allow_heat_start", False)
        or not 16 <= unit["min_c"] < unit["max_c"] <= 28
    ):
        return None
    low, high, current = (
        unit[key] for key in ("device_min_c", "device_max_c", "setpoint_c")
    )
    if None in (low, high, current):
        return None
    low, high, current = (Decimal(str(value)) for value in (low, high, current))
    step = Decimal("0.5")
    target = current + (step if action == "advance" else -step)
    if (
        (current - low) % step
        or not max(Decimal(16), low) <= min(current, target)
        or not max(current, target) <= min(Decimal(30), high)
    ):
        return None
    window = cadence.window_s(unit.get("report_interval")) + unit.get("bridge", 0)
    ages = unit["sample_ages"]
    # Relative to the newest report, like _direction.
    samples = [
        point
        for point, age in zip(unit["samples"], ages, strict=True)
        if age - ages[-1] <= window
    ]
    if len(samples) < 2 or not _fresh(unit) or samples[-1][1] < unit["min_c"]:
        return None
    if action == "advance":
        values = [value for _, value in samples]
        slope = trend_k_per_min(tuple(samples), NOW, window / 60)
        if (
            (samples[-1][0] - samples[0][0]).total_seconds() < 60
            or any(not unit["min_c"] <= value <= unit["max_c"] for value in values)
            or values[-1] > (unit["min_c"] + unit["max_c"]) / 2
            or values[-1] > values[-2]
            or slope is None
            or slope > 0
        ):
            return None
    if not _allowed_target(unit, float(target)):
        return None
    return {"index": index, "from_c": float(current), "to_c": float(target)}


def control(data):
    """Validate the whole plant before selecting at most one checked command.

    Ages are relative seconds, not timestamps. request_id is only echoed; no
    identifiers, clock, command execution or mutable controller state are used.
    The caller owns confirmation, pause/lock status, elapsed time and execution.
    Optional economic_step='advance'|'return' attests prior economy approval
    and HA ownership. It never precedes regular comfort control and
    cannot switch a device on. Return ownership/baseline is checked by HA.
    Optional last_known=true attests a plausible Celsius report older than
    the sensor's freshness limit through 1800 seconds, still representative
    according to HA. Optional report_interval_s is HA's learned typical report
    interval (0 < s <= 1800 or null); all report timing derives from it.
    Optional silence="plausible" attests that HA judged the gap before the
    newest (age 0) sample as an unchanged quiet sensor; it counts as contiguous. It permits
    a single heat setpoint step without inferring trend or persistence. HA
    owns report consumption; fresh commands win first.
    """
    if (
        type(data) is not dict
        or set(data) - {"full_range"} != {"request_id", "outdoor_c", "units"}
        or type(data.get("full_range", False)) is not bool
    ):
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
        if (
            type(raw) is not dict
            or type(raw.get("blocked")) is not bool
            or ("allow_heat_start" in raw and type(raw["allow_heat_start"]) is not bool)
            or ("last_known" in raw and raw["last_known"] is not True)
            or (
                raw.get("report_interval_s") is not None
                and not cadence.valid(raw["report_interval_s"])
            )
            or ("silence" in raw and raw["silence"] != "plausible")
            or (
                "last_known" in raw
                and (
                    raw.get("mode") != "heat"
                    or any(
                        key in raw
                        for key in ("economic_step", "allow_heat_start", "rollback_c")
                    )
                )
            )
            or (
                "economic_step" in raw
                and (
                    type(raw["economic_step"]) is not str
                    or raw["economic_step"] not in ("advance", "return")
                )
            )
        ):
            raise ValueError
        try:
            # Validate legacy v1 fields without granting them control authority.
            margin = (
                _number(raw["setpoint_margin_c"]) if "setpoint_margin_c" in raw else 0
            )
            if not 0 <= margin <= 3 or margin * 2 % 1:
                raise ValueError
            unit = _unit(
                {
                    key: value
                    for key, value in raw.items()
                    if key
                    not in (
                        "blocked",
                        "head_c",
                        "setpoint_margin_c",
                        "allow_heat_start",
                        "rollback_c",
                        "economic_step",
                        "last_known",
                        "report_interval_s",
                        "silence",
                    )
                }
            )
            unit["head_c"] = _temperature(raw.get("head_c"), True)
            unit["full_range"] = data.get("full_range", False)
        except OverflowError as exc:
            raise ValueError from exc
        units.append(
            {
                **unit,
                "blocked": raw["blocked"],
                "allow_heat_start": raw.get("allow_heat_start", False),
                "sample_ages": sorted(
                    (float(pair[0]) for pair in raw["samples"]), reverse=True
                ),
            }
        )
        units[-1]["report_interval"] = cadence.interval(
            raw.get("report_interval_s"), units[-1]["sample_ages"]
        )
        units[-1]["bridge"] = cadence.bridge(
            units[-1]["sample_ages"], raw.get("silence")
        )
        if "economic_step" in raw:
            units[-1]["economic_step"] = raw["economic_step"]
        if "last_known" in raw:
            ages = units[-1]["sample_ages"]
            if (
                not ages
                or not cadence.fresh_s(units[-1]["report_interval"])
                < ages[-1]
                <= cadence.MAX_INTERVAL_S
                or not 5 <= units[-1]["samples"][-1][1] <= 35
            ):
                raise ValueError
            units[-1]["last_known"] = True
    result = {"request_id": request_id, "command": None}
    if any(unit["mode"] not in ("heat", "off") for unit in units):
        return result
    # Pick the largest confirmed deviation. Use configuration order only for ties.
    candidates = []
    for index, unit in enumerate(units):
        if unit["blocked"] or not unit["samples"]:
            continue
        latest = unit["samples"][-1][1]
        if latest < unit["min_c"]:
            if unit["mode"] == "heat":
                candidates.append((unit["min_c"] - latest, index, 1))
            elif unit["mode"] == "off" and unit["allow_heat_start"]:
                candidates.append((unit["min_c"] - latest, index, 2))
        elif latest > unit["max_c"]:
            candidates.append((latest - unit["max_c"], index, -1))
        elif (
            unit["mode"] == "heat"
            and unit["setpoint_c"] is not None
            and unit["setpoint_c"] < unit["min_c"]
            and (direction := _direction(unit))
        ):
            candidates.append((0, index, direction))
    for _, index, direction in sorted(
        candidates,
        key=lambda item: (units[item[1]].get("last_known", False), -item[0]),
    ):
        command = (
            _heat_start_command(index, units[index])
            if direction == 2
            else _command(index, units[index], direction)
        )
        if command is not None:
            result["command"] = command
            break
    if result["command"] is not None:
        return result
    if not any("economic_step" in unit for unit in units):
        return result
    # A missing/stale active-room observation or unresolved cold demand is
    # not permission for an economic move elsewhere, even if a normal command
    # cannot currently be issued (trend, limit, pause or insufficient evidence).
    if any(
        unit["mode"] == "heat"
        and (
            not unit["samples"]
            or not _fresh(unit)
            or unit["samples"][-1][1] < unit["min_c"]
        )
        for unit in units
    ):
        return result
    # Release an attested economic advance before considering a new one.
    for action in ("return", "advance"):
        for index, unit in enumerate(units):
            if unit.get("economic_step") != action:
                continue
            if action == "advance" and any(
                other["mode"] == "heat"
                and other["samples"]
                and other["samples"][-1][1] > other["max_c"]
                for other in units
            ):
                continue
            command = _economic_command(index, unit)
            if command is not None:
                result["command"] = command
                return result
    return result
