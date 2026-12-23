"""Pure, conservative 15-minute economic inputs from EnergyPlanner context.

Output index i covers [now + i*15min, now + (i+1)*15min). Prices are
EUR/kWh, temperature °C, solar usable surplus kW, never gross PV production.
Normalized planner fields carry their units in their names. Source TTLs match
EnergyPlanner and are additionally bounded by generated_at on replay. Current
weather lasts at most one hour from generation; hourly forecasts apply forward
for one hour, never backwards. Ambiguous overlapping intervals are discarded.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
import math


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _time(value):
    try:
        value = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _rows(value):
    return (
        value
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        else ()
    )


def _intervals(rows, start_key, value_key, *, minutes=None):
    result = []
    for row in _rows(rows)[:1024]:
        if not isinstance(row, Mapping) or row.get("dataCorrect") is False:
            continue
        start, value = _time(row.get(start_key)), _number(row.get(value_key))
        if start is None or value is None:
            continue
        try:
            end = (
                start + timedelta(minutes=minutes) if minutes else _time(row.get("end"))
            )
        except OverflowError:
            continue
        if end is not None and timedelta(0) < end - start <= timedelta(hours=1):
            result.append((start, end, value))
    result.sort()
    # Do not choose an arbitrary winner or double-count ambiguous evidence.
    accepted, previous_end = [], None
    for i, row in enumerate(result):
        left_overlap = previous_end is not None and row[0] < previous_end
        right_overlap = i + 1 < len(result) and result[i + 1][0] < row[1]
        if not left_overlap and not right_overlap:
            accepted.append(row)
        previous_end = max(previous_end, row[1]) if previous_end else row[1]
    return accepted


def _integral(rows, start, end):
    total, covered = 0.0, timedelta(0)
    for left, right, value in rows:
        overlap = min(right, end) - max(left, start)
        if overlap > timedelta(0):
            covered += overlap
            total += value * (overlap / (end - start))
    return total, covered


def slots(
    plan,
    config,
    now,
    *,
    horizon=8,
    allow_unpriced=False,
    ac_power_w=None,
    interpolate_weather=False,
):
    """Return up to horizon consecutive complete-price slots; never write devices.

    Missing/invalid optional signals degrade independently. A configured price
    entity prevents fixed-price fallback, including when its feed is obsolete.
    PV requires explicit nonnegative base load and finite export remuneration.
    Current surplus limits the first-slot forecast or fills a missing one.
    It requires remuneration and is never added to forecast surplus.
    Invalid caller clock raises ValueError; malformed source data are ignored.
    """
    if not isinstance(now, datetime) or now.utcoffset() != timedelta(0):
        raise ValueError("now must be an aware UTC datetime")
    if not isinstance(plan, Mapping) or not isinstance(config, Mapping):
        return []
    generated = _time(plan.get("generated_at"))
    age = (now - generated).total_seconds() if generated else -1
    sources = plan.get("sources", {})
    sources = sources if isinstance(sources, Mapping) else {}

    def usable(key, ttl):
        return (
            bool(config.get(key))
            and 0 <= age <= ttl * 60
            and sources.get(key) == "available"
        )

    prices = (
        _intervals(plan.get("prices"), "start", "eur_per_kwh")
        if usable("price_entity", 90)
        else []
    )
    fixed = (
        _number(config.get("fixed_eur_kwh")) if not config.get("price_entity") else None
    )
    weather = (
        _intervals(plan.get("hourly_weather"), "at", "temperature_c", minutes=60)
        if usable("weather_entity", 180)
        else []
    )
    current = (
        _number(plan.get("current_weather_c"))
        if usable("weather_entity", 180)
        else None
    )
    # A current observation may fill the hour preceding the first forecast,
    # but must not be extrapolated through later forecast gaps.
    if (
        current is not None
        and generated is not None
        and (weather or not interpolate_weather)
    ):
        end = (
            min(generated + timedelta(hours=1), weather[0][0])
            if weather
            else generated + timedelta(hours=1)
        )
        if end > generated:
            weather.insert(0, (generated, end, current))
    base = _number(config.get("base_load_kw"))
    export = _number(config.get("export_eur_kwh"))
    production = []
    if (
        base is not None
        and base >= 0
        and export is not None
        and (usable("pv_entity", 1440) or usable("pv_tomorrow_entity", 1440))
    ):
        production = [
            (left, right, max(0.0, value - base))
            for left, right, value in _intervals(
                plan.get("pv_production"), "at", "production_kw", minutes=30
            )
            if value >= 0
        ]
    surplus = (
        _number(plan.get("current_surplus_kw"))
        if export is not None and usable("surplus_entity", 30)
        else None
    )
    result = []
    for index in range(min(192, horizon)):
        try:
            start = now + timedelta(minutes=15 * index)
            end = start + timedelta(minutes=15)
        except OverflowError:
            break
        price, covered = _integral(prices, start, end)
        if fixed is None and (covered != end - start or not math.isfinite(price)):
            if not allow_unpriced:
                break
            price = None
        temperature, weather_seconds = _integral(weather, start, end)
        if interpolate_weather:
            midpoint = start + (end - start) / 2
            for j, (left, right, value) in enumerate(weather):
                if (
                    left <= midpoint < right
                    and j + 1 < len(weather)
                    and weather[j + 1][0] == right
                ):
                    temperature = value + (weather[j + 1][2] - value) * (
                        (midpoint - left) / (right - left)
                    )
                    weather_seconds = end - start
                    break
        solar, pv_seconds = _integral(production, start, end)
        if index == 0 and surplus is not None:
            # Grid surplus already includes the current split load. Restore it
            # before comparing against PV minus the non-heating base load.
            measured = max(0.0, surplus + max(0, _number(ac_power_w) or 0) / 1000)
            solar = min(solar, measured) if pv_seconds else measured
        result.append(
            {
                "price": fixed if fixed is not None else price,
                "outdoor_c": temperature
                if weather_seconds == end - start and math.isfinite(temperature)
                else None,
                "solar_kw": solar if math.isfinite(solar) else 0.0,
            }
        )
    return result
