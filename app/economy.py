"""Stateless, diagnostic economics of one equivalent 15-minute heating dose.

Slots start now, spaced 15 minutes; forecasts refer to now +30/+60 minutes.
No thermal capacity, measured COP, actuator commands or savings guarantees.
The relative efficiency proxy is clamp(35/(35-outdoor), .65, 1.35), with
temperature lift clamped to 15..70 K. Later electrical dose is power_kw*.25;
now dose scales by later/now efficiency and exp(loss_k_h/delta * hours),
delta=max(5, room-outdoor_now). Loss is a room cooling rate, not building UA.
Missing loss with credible forecast uses max(.5, inferred cooling rate) K/h.
Missing power uses 1 kW, strictly diagnostic (including PV capped at that load).
PV is supplied surplus, never production; displaced export is an opportunity
cost. Import/export prices must both be explicit when solar is nonzero.
Advance requires a forecast crossing, room below midpoint, known power,
and saving > max(.01 EUR, 10% of absolute later cost) + 10% of both absolute
costs + .005 EUR. Estimated loss doubles that absolute floor and risk premium.
Negative prices alone never justify extra consumption: the comparison also
has to save without the additional time-loss energy. Inputs outside broad
source bounds raise ValueError; physically implausible room trajectories hold.
Forecast freshness/validation against observations belongs to the HA caller.
extra_kwh is signed: now electrical energy minus later electrical energy for
the equivalent dose, before PV allocation. Negative means a proxy advantage
outweighs the time loss; neither it nor saving_eur is a measured saving.
Advance due_minutes is always exactly 30 or 60, never interpolated.
"""

import math

if __package__:
    from .preview import MAX_UNITS
else:
    from preview import MAX_UNITS

UNIT_FIELDS = {
    "room_c",
    "min_c",
    "max_c",
    "forecast_30_c",
    "forecast_60_c",
    "power_kw",
    "loss_k_h",
}


def _number(value, low, high, nullable=False):
    if value is None and nullable:
        return None
    if type(value) not in (int, float):
        raise ValueError("Expected a finite number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("Number outside bounds") from exc
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError("Number outside bounds")
    return result


def _result(action, reason, due=None, now=None, later=None, extra=None):
    return {
        "action": action,
        "reason": reason,
        "due_minutes": due,
        "cost_now_eur": now,
        "cost_later_eur": later,
        "extra_kwh": extra,
        "saving_eur": None if now is None else later - now,
    }


def _efficiency(outdoor):
    return min(1.35, max(0.65, 35 / min(70, max(15, 35 - outdoor))))


def _cost(energy, slot, power, export):
    solar = min(energy, min(slot["solar_kw"], power) * 0.25)
    return (energy - solar) * slot["price"] + solar * (export or 0)


def _decide(unit, slots, export):
    room, low, high = (unit[key] for key in ("room_c", "min_c", "max_c"))
    if not 16 <= low < high <= 28:
        return _result("hold", "implausible_comfort")
    if room is None:
        return _result("hold", "missing_room")
    if not low <= room <= high:
        return _result("hold", "outside_comfort")
    forecasts = [
        (minutes, unit[key])
        for minutes, key in ((30, "forecast_30_c"), (60, "forecast_60_c"))
        if unit[key] is not None
    ]
    previous_minutes, previous = 0, room
    for minutes, value in forecasts:
        if (
            not 5 <= value <= 40
            or abs(value - previous) > 3 * (minutes - previous_minutes) / 60
        ):
            return _result("hold", "implausible_forecast")
        previous_minutes, previous = minutes, value
    due = next(
        (minutes for minutes, value in forecasts if value <= low and value < room), None
    )
    inferred = False
    loss = unit["loss_k_h"]
    if due is None:
        if forecasts:
            return _result("hold", "no_forecast_need")
        if loss is None or loss <= 0:
            return _result("hold", "missing_need_evidence")
        due = max(15, math.ceil((room - low) / loss * 4) * 15)
        if due > 105:
            return _result("hold", "need_beyond_horizon")
        inferred = True
    if len(slots) <= due // 15:
        return _result("hold", "missing_slots", due)
    first, future = slots[0], slots[due // 15]
    if first["outdoor_c"] is None or future["outdoor_c"] is None:
        return _result("hold", "missing_weather", due)
    if max(first["outdoor_c"], future["outdoor_c"]) >= room:
        return _result("hold", "implausible_heating_delta", due)
    if export is None and (first["solar_kw"] > 0 or future["solar_kw"] > 0):
        return _result("hold", "missing_export_price", due)
    estimated_loss = loss is None
    if estimated_loss:
        loss = max(
            0.5, max((room - value) * 60 / minutes for minutes, value in forecasts)
        )
    power = unit["power_kw"]
    normalized = power is None
    power = 1 if normalized else power
    if power <= 0 or loss > 3:
        return _result("hold", "implausible_load", due)
    dose = power * 0.25
    ratio = _efficiency(future["outdoor_c"]) / _efficiency(first["outdoor_c"])
    retention = math.exp(loss / max(5, room - first["outdoor_c"]) * due / 60)
    energy = dose * ratio * retention
    now, later = _cost(energy, first, power, export), _cost(dose, future, power, export)
    extra = energy - dose
    if normalized:
        return _result("hold", "normalized_power", due, now, later, extra)
    if inferred:
        return _result("hold", "diagnostic_need", due, now, later, extra)
    if room >= (low + high) / 2:
        return _result("hold", "midpoint_guard", due, now, later, extra)
    risk = 2 if estimated_loss else 1
    threshold = max(0.01 * risk, 0.1 * abs(later)) + risk * (
        0.1 * (abs(now) + abs(later)) + 0.005
    )
    saving_without_loss = later - _cost(dose * ratio, first, power, export)
    advance = later - now > threshold and saving_without_loss > threshold
    return _result(
        "advance" if advance else "wait",
        ("economic_estimated_loss" if estimated_loss else "economic_advantage")
        if advance
        else "insufficient_saving",
        due,
        now,
        later,
        extra,
    )


def economy(data):
    """Validate the entire exact-schema payload before returning any decisions.

    Bounds: prices/export -5..5 EUR/kWh; solar 0..100 kW; outdoor -50..60 C;
    room/forecasts -50..60 C or null; min/max 5..40 C; power 0..20 kW or null;
    loss 0..10 K/h or null. Zero power and loss>3 hold as implausible loads.
    0..8 slots and 1..MAX_UNITS units; bool, nonfinite, extra/missing keys reject.
    """
    if type(data) is not dict or set(data) != {"slots", "export_eur_kwh", "units"}:
        raise ValueError("Invalid payload fields")
    export = _number(data["export_eur_kwh"], -5, 5, True)
    if type(data["slots"]) is not list or not 0 <= len(data["slots"]) <= 8:
        raise ValueError("Invalid slots")
    slots = []
    for row in data["slots"]:
        if type(row) is not dict or set(row) != {"price", "outdoor_c", "solar_kw"}:
            raise ValueError("Invalid slot fields")
        slots.append(
            {
                "price": _number(row["price"], -5, 5),
                "outdoor_c": _number(row["outdoor_c"], -50, 60, True),
                "solar_kw": _number(row["solar_kw"], 0, 100),
            }
        )
    if type(data["units"]) is not list or not 1 <= len(data["units"]) <= MAX_UNITS:
        raise ValueError("Invalid units")
    units = []
    for row in data["units"]:
        if type(row) is not dict or set(row) != UNIT_FIELDS:
            raise ValueError("Invalid unit fields")
        units.append(
            {
                key: _number(
                    value,
                    0
                    if key in ("power_kw", "loss_k_h")
                    else 5
                    if key in ("min_c", "max_c")
                    else -50,
                    20
                    if key == "power_kw"
                    else 10
                    if key == "loss_k_h"
                    else 40
                    if key in ("min_c", "max_c")
                    else 60,
                    key not in ("min_c", "max_c"),
                )
                for key, value in row.items()
            }
        )
    return {"decisions": [_decide(unit, slots, export) for unit in units]}
