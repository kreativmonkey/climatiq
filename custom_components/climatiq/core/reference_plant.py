"""One read-only quarter-hour of a conventional heating thermostat.

The shadow plant and the observed settings use the same split response model.
Their difference is conditional on that model's observational estimates.
"""

from math import ceil, floor, isfinite

from . import mpc_learning

NORMAL_FAN_PERCENT = 40
HALF_HYSTERESIS_K = 0.25


def _device_target(unit, midpoint):
    """Use the nearest target on the device's grid within the model range."""
    step = unit.get("step_c")
    low, high = unit.get("device_min_c"), unit.get("device_max_c")
    if (
        not all(type(v) in (int, float) and isfinite(v) for v in (step, low, high))
        or step <= 0
    ):
        return None
    first = ceil((max(16, low) - low) / step - 1e-9)
    last = floor((min(30, high) - low) / step + 1e-9)
    if first > last:
        return None
    index = floor((midpoint - low) / step + 0.5)
    return low + step * min(last, max(first, index))


def _probe(unit):
    return unit.get("temperature") or unit["entity"]


def _normal_fan(unit):
    levels = (
        level
        for level in (unit.get("fan_levels") or ())
        if type(level) in (int, float) and 0 < level <= 100
    )
    return min(
        levels,
        key=lambda level: (abs(level - NORMAL_FAN_PERCENT), level),
        default=0 if "fan_levels" in unit else NORMAL_FAN_PERCENT,
    )


def _thermostat_actions(units):
    bands, active = {}, set()
    for unit in units:
        probe = _probe(unit)
        low, high = unit["min_c"], unit["max_c"]
        previous_low, previous_high = bands.get(probe, (low, high))
        bands[probe] = max(low, previous_low), min(high, previous_high)
        if unit["mode"] == "heat":
            active.add(probe)

    actions = {}
    valid = True
    # Entity order breaks ties between eligible heads on the same probe.
    for unit in sorted(units, key=lambda u: u["entity"]):
        probe = _probe(unit)
        low, high = bands[probe]
        midpoint = (low + high) / 2
        hysteresis = max(0, min(HALF_HYSTERESIS_K, (high - low) / 2))
        target = _device_target(unit, midpoint)
        valid = valid and low <= high and target is not None
        if unit["mode"] == "heat":
            # With automatic starts disabled, leave the head enabled at the
            # fixed thermostat target so the equipment can cycle internally.
            heating = (
                unit.get("can_start") is not True
                or unit["room_c"] < midpoint + hysteresis
            )
        else:
            heating = (
                probe not in active
                and unit.get("can_start") is True
                and unit["room_c"] <= midpoint - hysteresis
            )
            if heating:
                active.add(probe)
        actions[unit["entity"]] = {
            "entity": unit["entity"],
            "mode": "heat" if heating else "off",
            "setpoint_c": unit["setpoint_c"] if target is None else target,
            "fan": _normal_fan(unit),
        }
    return [actions[unit["entity"]] for unit in units], valid


def _rooms(units, prediction):
    return {
        _probe(unit): room
        for unit, room in zip(units, prediction["rooms_c"], strict=True)
    }


def forecast(model, frame, previous=None):
    """Compare current readback settings with one fixed-midpoint relay step.

    ``frame`` supplies measured weather, ventilation, comfort bands and device
    limits. The relay uses the midpoint of the shared comfort band and a
    fixed normal fan.
    Pass ``next`` from the preceding interval to continue its simulated state,
    or pass ``None`` to initialize it from the measured plant. The caller owns
    reanchoring, measurement quality gates, and interval accounting.

    Positive confidence requires a valid device grid and shared band as well
    as model evidence for both branches. For an unseen shadow transition,
    observed steady operation with the same head combination, fan levels and
    weather gives partial confidence. The transition remains an estimate.
    Shadow confidence can only decrease until reanchored.
    """
    measured = frame["units"]
    actual = mpc_learning.predict(model, frame, measured)
    reference_frame = frame
    if previous is not None:
        reference_frame = {
            **frame,
            "units": [
                {**unit, **previous["units"][unit["entity"]]} for unit in measured
            ],
            "power_w": previous["power_w"],
            "power_fresh": True,
        }
    units = reference_frame["units"]
    actions, valid_thermostats = _thermostat_actions(units)
    reference = mpc_learning.predict(model, reference_frame, actions)
    confidence = reference["confidence"]
    if not confidence and valid_thermostats and model:
        # Ask for support at the destination with no setpoint, fan or mode
        # change. Retain the original prediction with its estimated start-up load.
        steady = {
            **reference_frame,
            "units": [{**u, **a} for u, a in zip(units, actions, strict=True)],
        }
        confidence = 0.5 * mpc_learning.predict(model, steady, actions)["confidence"]
    if not valid_thermostats:
        confidence = 0.0
    if previous is not None:
        confidence = min(confidence, previous["confidence"])
    next_units = {}
    for unit, action, room in zip(units, actions, reference["rooms_c"], strict=True):
        next_units[unit["entity"]] = {
            "mode": action["mode"],
            "setpoint_c": action["setpoint_c"],
            "fan": action["fan"],
            "room_c": room,
            "trend": room - unit["room_c"],
        }
    comparison_confidence = min(confidence, actual["confidence"])
    return {
        "next": {
            "units": next_units,
            "power_w": reference["power_w"],
            "confidence": confidence,
        },
        "reference_w": reference["power_w"],
        "predicted_w": actual["power_w"],
        "reference_rooms": _rooms(units, reference),
        "predicted_rooms": _rooms(measured, actual),
        "supported": comparison_confidence > 0,
        "confidence": comparison_confidence,
        "actions": actions,
    }
