"""Cache the energy sources and expose compact per-system diagnostics."""

from datetime import datetime
import asyncio
import logging

from .energy_plan import EnergyPlanner

_LOGGER = logging.getLogger(__name__)


def summarize(plan):
    """Keep long provider arrays out of HA Recorder."""
    prices = plan["prices"]
    weather = plan["hourly_weather"]
    pv = plan["pv_production"]
    windows = plan["favorable_heating_windows"]
    now = datetime.fromisoformat(plan["generated_at"])
    price = next(
        (
            row["eur_per_kwh"]
            for row in prices
            if datetime.fromisoformat(row["start"])
            <= now
            < datetime.fromisoformat(row["end"])
        ),
        None,
    )
    cheapest = windows[0] if windows else {}
    peak = max(pv, key=lambda row: row["production_kw"], default={})
    # Tariff and production are separate signals. Generation alone cannot
    # establish an export, so do not award imaginary savings for solar power.
    return {
        "status": plan["status"],
        "generated_at": plan["generated_at"],
        "sources": plan["sources"],
        "reasons": plan["reasons"],
        "current_weather_c": plan["current_weather_c"],
        "weather_hours": len(weather),
        "next_temperature_c": weather[0]["temperature_c"] if weather else None,
        "forecast_min_c": min((r["temperature_c"] for r in weather), default=None),
        "price_intervals": len(prices),
        "price_eur_kwh": price,
        "lowest_eur_kwh": cheapest.get("eur_per_kwh"),
        "lowest_at": cheapest.get("start"),
        "pv_intervals": len(pv),
        "pv_peak_kw": peak.get("production_kw"),
        "pv_peak_at": peak.get("at") if peak.get("production_kw") else None,
        "current_surplus_kw": plan["current_surplus_kw"],
        "advisory_only": True,
    }


class Planning:
    def __init__(self, hass, entry):
        self.planner = EnergyPlanner(hass)
        self.entry = entry
        self.summary = {}
        self.plan = None
        self.last = None
        self.configured = entry.data.get("fixed_eur_kwh") is not None or any(
            entry.data.get(k)
            for k in (
                "weather_entity",
                "price_entity",
                "pv_entity",
                "pv_tomorrow_entity",
                "surplus_entity",
            )
        )

    async def update(self, now):
        if not self.configured or (
            self.last
            and 0 <= (now - self.last).total_seconds() < 300
            and now.minute // 15 == self.last.minute // 15
        ):
            return
        self.last = now
        self.plan = None
        try:
            async with asyncio.timeout(5):
                plan = await self.planner.async_plan(self.entry.data, now)
                self.summary = summarize(plan)
                self.plan = plan
                fixed = self.entry.data.get("fixed_eur_kwh")
                if fixed is not None and not self.entry.data.get("price_entity"):
                    self.summary.update(
                        price_eur_kwh=fixed, status="ready", fixed_tariff=True
                    )
                self.summary["advisory_only"] = not (
                    self.entry.data.get("economic_control") is True
                    and self.entry.data.get("native_control") is True
                )
        except Exception:
            self.summary = {"status": "unavailable", "advisory_only": True}
            _LOGGER.warning("Energy outlook unavailable", exc_info=True)
