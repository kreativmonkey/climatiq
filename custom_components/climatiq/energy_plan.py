"""Optional energy context, never a heat request or an actuator interface.

Keep one EnergyPlanner per config entry. All prices require explicit
unit_of_measurement EUR/kWh. All returned
times are UTC. Favorable means the lowest observed tariff, not an instruction.
"""

import asyncio
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from homeassistant.exceptions import HomeAssistantError

UTC = timezone.utc


def _rows(value):
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _time(value):
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        return (
            stamp.astimezone(UTC)
            if isinstance(stamp, datetime) and stamp.tzinfo
            else None
        )
    except (ValueError, TypeError, OverflowError):
        return None


def _iso(stamp):
    return stamp.astimezone(UTC).isoformat()


class EnergyPlanner:
    """Read HA state and the weather forecast service; cache per instance."""

    def __init__(self, hass):
        self.hass = hass
        self._weather = None
        self._lock = asyncio.Lock()

    async def _forecast(self, entity, now):
        async with self._lock:
            if self._weather:
                source, at, rows = self._weather
                if source == entity and timedelta(0) <= now - at < timedelta(
                    minutes=30
                ):
                    return rows
            try:
                async with asyncio.timeout(10):
                    response = await self.hass.services.async_call(
                        "weather",
                        "get_forecasts",
                        {"entity_id": entity, "type": "hourly"},
                        blocking=True,
                        return_response=True,
                    )
                rows = response.get(entity, {}).get("forecast", [])
                rows = rows if _rows(rows) else []
            except (
                HomeAssistantError,
                TypeError,
                AttributeError,
                ValueError,
                TimeoutError,
            ):
                rows = []
            self._weather = (entity, now, rows)
            return rows

    async def async_plan(self, config, now_datetime):
        """Return JSON context for the next 48 h; require an aware caller clock.

        Sources: weather_entity, price_entity, pv_entity, pv_tomorrow_entity,
        surplus_entity. TTLs: weather 3h, price 90min, PV 24h, surplus 30min.
        dataCorrect=false invalidates a source or row.
        today/tomorrow arrays use local midnight plus elapsed 15-minute slots;
        DST days require 92/100 entries. Timestamped data use explicit offsets.
        Solcast period_end means the end of a 30-minute production estimate.
        """
        now = _time(now_datetime)
        if now is None:
            raise ValueError("now_datetime must be timezone aware")
        horizon = now + timedelta(hours=48)
        reasons, sources = [], {}

        def state(key):
            entity = config.get(key)
            item = self.hass.states.get(entity) if isinstance(entity, str) else None
            good = item is not None and item.state not in ("unknown", "unavailable")
            ttl = {
                "weather_entity": 180,
                "price_entity": 90,
                "pv_entity": 1440,
                "pv_tomorrow_entity": 1440,
            }.get(key, 30)
            fresh = good and timedelta(0) <= now - item.last_reported <= timedelta(
                minutes=ttl
            )
            if fresh and item.attributes.get("dataCorrect") is False:
                sources[key] = "invalid_data"
                return None
            sources[key] = (
                "available" if fresh else "missing" if not entity else "unavailable"
            )
            return item if fresh else None

        weather = state("weather_entity")
        current, forecasts = None, []
        if weather:
            unit = weather.attributes.get("temperature_unit")
            value = _number(weather.attributes.get("temperature"))
            if value is not None and unit in ("°C", "°F"):
                current = round((value - 32) / 1.8 if unit == "°F" else value, 3)
            for row in (await self._forecast(config["weather_entity"], now))[:192]:
                if not isinstance(row, Mapping) or row.get("dataCorrect") is False:
                    continue
                at, value = _time(row.get("datetime")), _number(row.get("temperature"))
                if (
                    at
                    and now <= at < horizon
                    and value is not None
                    and unit in ("°C", "°F")
                ):
                    forecasts.append(
                        {
                            "at": _iso(at),
                            "temperature_c": round(
                                (value - 32) / 1.8 if unit == "°F" else value, 3
                            ),
                        }
                    )
            if not forecasts:
                reasons.append("hourly_weather_unavailable")

        prices = state("price_entity")
        slots = {}
        if prices and prices.attributes.get("unit_of_measurement") != "EUR/kWh":
            sources["price_entity"] = "invalid_unit"
            prices = None
        if prices:
            attrs = prices.attributes
            local = now.astimezone(ZoneInfo(self.hass.config.time_zone))
            for offset, key in enumerate(("today", "tomorrow")):
                rows = attrs.get(key)
                if not _rows(rows) or not rows:
                    continue
                day = local.date() + timedelta(days=offset)
                start = datetime.combine(
                    day, datetime.min.time(), local.tzinfo
                ).astimezone(UTC)
                end = datetime.combine(
                    day + timedelta(days=1), datetime.min.time(), local.tzinfo
                ).astimezone(UTC)
                if len(rows) != int((end - start).total_seconds() / 900):
                    reasons.append("ambiguous_or_incomplete_" + key)
                    continue
                for index, row in enumerate(rows):
                    value = (
                        _number(row.get("total"))
                        if isinstance(row, Mapping)
                        and row.get("dataCorrect") is not False
                        else None
                    )
                    at = start + timedelta(minutes=15 * index)
                    if value is not None:
                        slots[at] = (at + timedelta(minutes=15), value)
            rows = attrs.get("data", [])
            if _rows(rows):
                for row in rows[:512]:
                    if not isinstance(row, Mapping) or row.get("dataCorrect") is False:
                        continue
                    at, end = _time(row.get("start")), _time(row.get("end"))
                    value = _number(row.get("total"))
                    if (
                        "total" not in row
                        and attrs.get("unit_of_measurement") == "EUR/kWh"
                    ):
                        value = _number(row.get("price", row.get("value")))
                    if (
                        at
                        and end
                        and timedelta(0) < end - at <= timedelta(hours=1)
                        and value is not None
                    ):
                        slots[at] = (end, value)
        tariff = [
            {
                "start": _iso(max(at, now)),
                "end": _iso(min(end, horizon)),
                "eur_per_kwh": value,
            }
            for at, (end, value) in sorted(slots.items())
            if at < horizon and end > now
        ]
        # Overlapping generic intervals cannot safely be ranked.
        if any(a["end"] > b["start"] for a, b in zip(tariff, tariff[1:])):
            tariff = []
            reasons.append("overlapping_prices")
        if prices and not tariff:
            sources["price_entity"] = "no_usable_data"
        if not tariff:
            reasons.append("no_price_windows")
        minimum = min((row["eur_per_kwh"] for row in tariff), default=None)
        windows = [dict(row) for row in tariff if row["eur_per_kwh"] == minimum]

        production_by_time = {}
        for key in ("pv_entity", "pv_tomorrow_entity"):
            pv = state(key)
            if not pv:
                continue
            accepted = 0
            rows = pv.attributes.get(
                "detailedForecast", pv.attributes.get("forecast", [])
            )
            if _rows(rows):
                for row in rows[:512]:
                    if not isinstance(row, Mapping) or row.get("dataCorrect") is False:
                        continue
                    end = _time(row.get("period_end"))
                    at = _time(row.get("period_start", row.get("datetime")))
                    if at is None and end:
                        at = end - timedelta(minutes=30)
                    value = _number(row.get("pv_estimate"))
                    if (
                        at
                        and value is not None
                        and value >= 0
                        and now - timedelta(minutes=30) < at < horizon
                    ):
                        if at in production_by_time and production_by_time[at] != value:
                            reasons.append("conflicting_pv_forecasts")
                            production_by_time[at] = None
                        else:
                            production_by_time.setdefault(at, value)
                        accepted += 1
            reasons.append("pv_production_is_not_surplus")
            if not accepted:
                sources[key] = "no_usable_data"
        production = [
            {"at": _iso(at), "production_kw": value}
            for at, value in sorted(production_by_time.items())
            if value is not None
        ]
        surplus = state("surplus_entity")
        surplus_kw = None
        if surplus:
            value = _number(surplus.state)
            unit = surplus.attributes.get("unit_of_measurement")
            if value is not None and unit in ("W", "kW"):
                surplus_kw = value / 1000 if unit == "W" else value
            else:
                sources["surplus_entity"] = "no_usable_data"
            reasons.append("current_surplus_is_not_a_forecast")
        reasons.extend(
            key + "_" + value for key, value in sources.items() if value != "available"
        )
        return {
            "status": "ready"
            if tariff
            else "partial"
            if forecasts or production or current is not None or surplus_kw is not None
            else "unavailable",
            "generated_at": _iso(now),
            "reasons": list(dict.fromkeys(reasons)),
            "sources": sources,
            "current_weather_c": current,
            "hourly_weather": forecasts,
            "prices": tariff,
            "favorable_heating_windows": windows,
            "window_basis": "lowest_available_tariff" if windows else None,
            "pv_production": production,
            "current_surplus_kw": surplus_kw,
        }
