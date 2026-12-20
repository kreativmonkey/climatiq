"""Estimate delivered room warming in K/h, independent of the building envelope.

An aggregate AC meter measures electrical input, not thermal output. Allocate
it by estimated demand, then learn the room response per nominal load. Water
radiators use valve position or thermostat demand and a slow emitter instead.
"""

from math import exp, isfinite


def number(value, default=None):
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        if -1e12 < value < 1e12 and isfinite(value):
            return float(value)
    return default


def demand(unit, room):
    """Approximate fractional demand when the thermostat controls delivery."""
    if unit.get("mode") != "heat":
        return 0.0
    target = number(unit.get("setpoint_c"))
    fraction = 0.5 if target is None else min(1, max(0, target - room + 0.25))
    if unit.get("kind") == "radiator":
        return fraction
    fan = min(100, max(0, number(unit.get("fan"), 50)))
    return fraction * (0.6 + 0.004 * fan)


def loads(units, power_w):
    """Return one load per device. Assume a dedicated shared AC meter."""
    result = {}
    air = {}
    for key, unit in units.items():
        load = demand(unit, number(unit.get("room_c"), 20))
        if unit.get("kind") == "radiator":
            valve = number(unit.get("valve_pct"))
            if valve is not None:
                load = min(1, max(0, valve / 100))
        elif unit.get("mode") == "heat":
            air[key] = max(0.05, load)
        result[key] = load
    power = number(power_w)
    if power is not None and power >= 0 and air:
        # Nominal 1 kW per head. The learned gain absorbs COP and sizing.
        total = sum(air.values())
        for key, weight in air.items():
            result[key] = min(2, max(0, power - 10) / 1000 * weight / total)
    return result


def emitter(load, previous, hours, radiator):
    """Return interval mean and end output of a first-order emitter."""
    if not radiator or hours <= 0:
        return load, load
    decay = exp(-hours / 0.33)
    end = load + (previous - load) * decay
    return load + (previous - end) * 0.33 / hours, end


def equipment(unit):
    return {"gain": 1.0 if unit.get("kind") == "radiator" else 2.0, "samples": 0}


def learn(devices, loads, residual):
    """Normalized gradient update. Concurrent emitters share the residual."""
    scale = 0.1 + sum(load**2 for load in loads.values())
    for key, load in loads.items():
        if load >= 0.1:
            device = devices[key]
            device["gain"] = min(
                10, max(0.1, device["gain"] + 0.12 * residual * load / scale)
            )
            device["samples"] += 1


def learn_capacity(devices, demand, loads, hours):
    """Estimate nominal electrical load at full demand from sustained calls."""
    for key, fraction in demand.items():
        if fraction >= 0.6:
            device = devices[key]
            old = device.get("capacity", 1.0)
            measured = min(2, max(0.1, loads[key] / fraction))
            device["capacity"] = old + (1 - exp(-hours / 2)) * (measured - old)
