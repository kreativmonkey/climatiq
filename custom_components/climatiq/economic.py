"""HA side of the optional short-horizon heat comparison."""

import asyncio
from datetime import datetime
import logging
from statistics import median

from . import api, cadence
from .economic_slots import slots

_LOGGER = logging.getLogger(__name__)


def number(value, lower, upper):
    return type(value) in (float, int) and lower <= value <= upper


def cooling_rate(history):
    """Median cooling in separate 30-minute off windows, without filling gaps."""
    rates = []
    start = previous = None
    for at, temp, mode, _ in history:
        if mode != "off" or (previous and at - previous > 360):
            start = None
        previous = at
        if mode != "off":
            continue
        if start is None:
            start = at, temp
        elif at - start[0] >= 1800:
            drop = (start[1] - temp) * 3600 / (at - start[0])
            if 0 < drop <= 3:
                rates.append(drop)
            start = at, temp
    return round(median(rates), 4) if len(rates) >= 6 else None


def forecast(room, horizon):
    quality = room.get("thermal_quality", {}).get(str(horizon), {})
    selected = quality.get("selected_model")
    value = room.get(f"thermal_forecast_{horizon}_c")
    if (
        room.get("thermal_status") in ("observing", "held")
        and quality.get("status") == "validated"
        and selected in ("baseline", "optional")
        and number(quality.get(f"mae_{selected}_c"), 0, 0.5)
        and number(value, -20, 50)
    ):
        return value
    return None


def _decision(item, unit, window):
    """Treat the app as a proposal. Reject incomplete or contradictory results."""
    if not isinstance(item, dict) or item.get("action") not in (
        "hold",
        "advance",
        "wait",
    ):
        raise ValueError
    reason = item.get("reason")
    if (
        not isinstance(reason, str)
        or not reason.isascii()
        or not reason.replace("_", "").isalnum()
        or len(reason) > 64
    ):
        raise ValueError
    result = {"action": item["action"], "reason": reason}
    due = item.get("due_minutes")
    if due is not None and (type(due) is not int or due % 15 or not 15 <= due <= 105):
        raise ValueError
    result["due_minutes"] = due
    for key in ("cost_now_eur", "cost_later_eur", "extra_kwh", "saving_eur"):
        value = item.get(key)
        if value is not None and not number(value, -1000, 1000):
            raise ValueError
        result[key] = value
    if item["action"] == "advance":
        current = unit["room_c"]
        lower, upper = unit["min_c"], unit["max_c"]
        predicted = unit.get(f"forecast_{due}_c")
        if not (
            due in (30, 60)
            and due // 15 < len(window)
            and number(unit["power_kw"], 0.05, 50)
            and number(current, lower, (lower + upper) / 2)
            and number(predicted, lower - 3, lower)
            and predicted < current
            and number(result["saving_eur"], 0.00001, 1000)
            and number(result["extra_kwh"], -100, 100)
            and number(result["cost_now_eur"], -1000, 1000)
            and number(result["cost_later_eur"], -1000, 1000)
            and result["cost_later_eur"] > result["cost_now_eur"]
            and abs(
                result["cost_later_eur"] - result["cost_now_eur"] - result["saving_eur"]
            )
            < 0.0001
        ):
            raise ValueError
    return result


async def compare(hass, config, plan, rooms, profiles, learning, now, watts):
    """At most one indoor unit can use a measured plant load as its proxy."""
    try:
        if (
            not plan
            or not 0
            <= (now - datetime.fromisoformat(plan["generated_at"])).total_seconds()
            <= 360
        ):
            return []
        window = slots(plan, config, now)
        if not window:
            return []
        solo = sum(p["mode"] == "heat" for p in profiles) == 1 and all(
            p["mode"] in ("off", "heat") for p in profiles
        )
        units = []
        for room, profile, unit in zip(rooms, profiles, config["units"], strict=True):
            usable = room.get("room_sensor_quality", {}).get("status") in (
                "fresh",
                "stable",
            )
            units.append(
                {
                    "room_c": room["room_c"] if usable else None,
                    "min_c": profile.get("min_c", unit["min_c"]),
                    "max_c": profile.get("max_c", unit["max_c"]),
                    "forecast_30_c": forecast(room, 30) if usable else None,
                    "forecast_60_c": forecast(room, 60) if usable else None,
                    "power_kw": watts / 1000
                    if solo and profile["mode"] == "heat" and number(watts, 50, 20000)
                    else None,
                    "loss_k_h": cooling_rate(learning.rows[unit["climate"]]),
                }
            )
        payload = {
            "slots": window,
            "units": units,
            "export_eur_kwh": config.get("export_eur_kwh"),
        }
        async with asyncio.timeout(2):
            data = await api._request(hass, config["url"], "economy", payload)
        decisions = data["decisions"]
        if not isinstance(decisions, list) or len(decisions) != len(units):
            raise ValueError
        return [
            {
                **_decision(decision, unit, window),
                "power_kw": unit["power_kw"],
                "loss_k_h": unit["loss_k_h"],
                "normalized": unit["power_kw"] is None,
                "solar_kw": round(window[0]["solar_kw"], 3),
                "slot_count": len(window),
            }
            for decision, unit in zip(decisions, units, strict=True)
        ]
    except Exception:
        _LOGGER.debug("No usable economic comparison this cycle", exc_info=True)
        return []


def economic_step_valid(profile, step):
    """Independent limits on economic moves. A return also needs ownership."""
    window = cadence.window(profile)
    samples = [(age, value) for age, value in profile["samples"] if 0 <= age <= window]
    if (
        profile.get("blocked")
        or profile["mode"] != "heat"
        or profile["step_c"] != 0.5
        or step not in ("advance", "return")
        or len(samples) < 2
        or not cadence.fresh(profile)
        or samples[0][0] - samples[-1][0] < 60
    ):
        return False
    low, high = profile["min_c"], profile["max_c"]
    before = profile["setpoint_c"]
    floor, ceiling = profile["device_min_c"], profile["device_max_c"]
    if not (
        16 <= low < high <= 28
        and number(floor, -50, 60)
        and number(ceiling, -50, 60)
        and number(before, max(floor, 16), min(ceiling, 30))
        and (before - floor) % 0.5 == 0
    ):
        return False
    latest = samples[-1][1]
    if step == "return":
        head = profile.get("head_c")
        return (
            (head is None or before > head - 1)
            and before - 0.5 >= max(floor, 16)
            and latest >= low
        )
    return (
        before + 0.5 <= min(30, ceiling)
        and all(low <= value <= high for _, value in samples)
        and latest <= (low + high) / 2
        and latest <= samples[-2][1]
    )
