"""Energy context with real HA states/service dispatch, never device services."""

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.core import SupportsResponse

from custom_components.climatiq.ha_host import HomeAssistantHost
from custom_components.climatiq.energy_plan import EnergyPlanner

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


def put(hass, entity, value, attrs, now=NOW):
    hass.states.async_set(entity, str(value), attrs)
    # Explicit test clock; no reliance on the machine's calendar.
    hass.states.get(entity).last_reported = now


async def test_missing_and_invalid_clock(hass):
    planner = EnergyPlanner(HomeAssistantHost(hass, None))
    result = await planner.async_plan({}, NOW)
    assert result["status"] == "unavailable"
    assert result["favorable_heating_windows"] == []
    assert "no_price_windows" in result["reasons"]
    with pytest.raises(ValueError):
        await planner.async_plan({}, datetime(2026, 1, 1))


async def test_tariffs_zero_negative_generic_and_surplus(hass):
    await hass.config.async_set_time_zone("Europe/Berlin")
    put(
        hass,
        "sensor.price",
        0,
        {
            "unit_of_measurement": "EUR/kWh",
            "today": [{"total": 0}] * 96,
            "data": [
                {
                    "start": NOW.isoformat(),
                    "end": (NOW + timedelta(minutes=15)).isoformat(),
                    "total": -0.2,
                }
            ],
        },
    )
    put(
        hass,
        "sensor.pv",
        1,
        {"detailedForecast": [{"period_start": NOW.isoformat(), "pv_estimate": 2.5}]},
    )
    put(hass, "sensor.surplus", 1500, {"unit_of_measurement": "W"})
    result = await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(
        {
            "price_entity": "sensor.price",
            "pv_entity": "sensor.pv",
            "surplus_entity": "sensor.surplus",
        },
        NOW,
    )
    assert result["status"] == "ready"
    assert result["favorable_heating_windows"][0]["eur_per_kwh"] == -0.2
    assert any(row["eur_per_kwh"] == 0 for row in result["prices"])
    assert result["current_surplus_kw"] == 1.5
    assert result["pv_production"][0]["production_kw"] == 2.5
    assert "pv_production_is_not_surplus" in result["reasons"]
    assert "command" not in result


@pytest.mark.parametrize("day,count", [("2026-03-29", 92), ("2026-10-25", 100)])
async def test_dst_elapsed_slots_and_ambiguous_arrays(hass, day, count):
    await hass.config.async_set_time_zone("Europe/Berlin")
    from zoneinfo import ZoneInfo

    now = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo("Europe/Berlin"))
    put(
        hass,
        "sensor.price",
        0,
        {"unit_of_measurement": "EUR/kWh", "today": [{"total": 0.1}] * count},
        now,
    )
    planner = EnergyPlanner(HomeAssistantHost(hass, None))
    result = await planner.async_plan({"price_entity": "sensor.price"}, now)
    assert len(result["prices"]) == count
    assert len({row["start"] for row in result["prices"]}) == count
    put(
        hass,
        "sensor.price",
        0,
        {"unit_of_measurement": "EUR/kWh", "today": [{"total": 0.1}] * 96},
        now,
    )
    result = await planner.async_plan({"price_entity": "sensor.price"}, now)
    assert result["prices"] == []
    assert "ambiguous_or_incomplete_today" in result["reasons"]


async def test_weather_service_cache_is_per_instance(hass):
    calls = []

    async def forecast(call):
        calls.append(call.data)
        return {
            "weather.test": {
                "forecast": [
                    {
                        "datetime": (NOW + timedelta(hours=1)).isoformat(),
                        "temperature": 41,
                    }
                ]
            }
        }

    hass.services.async_register(
        "weather", "get_forecasts", forecast, supports_response=SupportsResponse.ONLY
    )
    put(hass, "weather.test", "cloudy", {"temperature": 32, "temperature_unit": "°F"})
    planner = EnergyPlanner(HomeAssistantHost(hass, None))
    result = await planner.async_plan({"weather_entity": "weather.test"}, NOW)
    assert result["current_weather_c"] == 0
    assert result["hourly_weather"][0]["temperature_c"] == 5
    await planner.async_plan(
        {"weather_entity": "weather.test"}, NOW + timedelta(minutes=29)
    )
    assert len(calls) == 1
    await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(
        {"weather_entity": "weather.test"}, NOW
    )
    assert len(calls) == 2
    put(
        hass,
        "weather.test",
        "cloudy",
        {"temperature": 0, "temperature_unit": "°C"},
        NOW + timedelta(minutes=30),
    )
    await planner.async_plan(
        {"weather_entity": "weather.test"}, NOW + timedelta(minutes=30)
    )
    assert len(calls) == 3
    assert calls[0]["type"] == "hourly"


async def test_failed_weather_stale_sources_and_invalid_intervals(hass):
    put(hass, "weather.test", "sunny", {"temperature": 12, "temperature_unit": "°C"})
    planner = EnergyPlanner(HomeAssistantHost(hass, None))
    result = await planner.async_plan({"weather_entity": "weather.test"}, NOW)
    assert "hourly_weather_unavailable" in result["reasons"]
    put(
        hass,
        "sensor.price",
        0,
        {
            "unit_of_measurement": "EUR/kWh",
            "data": [
                {
                    "start": NOW.isoformat(),
                    "end": (NOW + timedelta(hours=1)).isoformat(),
                    "price": 0,
                },
                {
                    "start": (NOW + timedelta(minutes=15)).isoformat(),
                    "end": (NOW + timedelta(hours=1)).isoformat(),
                    "price": 1,
                },
                {"start": "invalid", "total": float("nan")},
            ],
        },
    )
    result = await planner.async_plan({"price_entity": "sensor.price"}, NOW)
    assert "overlapping_prices" in result["reasons"]
    assert result["prices"] == []
    result = await planner.async_plan(
        {"weather_entity": "weather.test"}, NOW + timedelta(minutes=181)
    )
    assert result["sources"]["weather_entity"] == "unavailable"


async def test_generic_price_units_timestamp_offsets_and_unknown(hass):
    put(
        hass,
        "sensor.price",
        0,
        {
            "unit_of_measurement": "EUR/kWh",
            "data": [
                {
                    "start": "2026-12-15T13:00:00+01:00",
                    "end": "2026-12-15T13:15:00+01:00",
                    "value": -1,
                },
                {
                    "start": "2026-12-15T13:15:00",
                    "end": "2026-12-15T13:30:00",
                    "value": -2,
                },
            ],
        },
    )
    result = await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(
        {"price_entity": "sensor.price"}, NOW
    )
    assert len(result["prices"]) == 1
    assert result["prices"][0]["eur_per_kwh"] == -1
    put(hass, "sensor.price", "unavailable", {})
    result = await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(
        {"price_entity": "sensor.price"}, NOW
    )
    assert result["prices"] == []


async def test_slow_feeds_readonly_rows_tomorrow_and_quality(hass):
    from types import MappingProxyType

    tomorrow = NOW + timedelta(days=1)
    put(
        hass,
        "sensor.pv",
        1,
        {
            "forecast": (
                MappingProxyType({"period_start": NOW.isoformat(), "pv_estimate": 1}),
            )
        },
        NOW - timedelta(hours=20),
    )
    put(
        hass,
        "sensor.pv_tomorrow",
        1,
        {
            "detailedForecast": (
                MappingProxyType(
                    {"period_start": tomorrow.isoformat(), "pv_estimate": 3}
                ),
            )
        },
        NOW - timedelta(hours=20),
    )
    put(
        hass,
        "sensor.price",
        0,
        {
            "unit_of_measurement": "EUR/kWh",
            "data": (
                MappingProxyType(
                    {
                        "start": NOW.isoformat(),
                        "end": (NOW + timedelta(minutes=15)).isoformat(),
                        "total": 0,
                    }
                ),
            ),
        },
        NOW - timedelta(minutes=89),
    )
    config = {
        "pv_entity": "sensor.pv",
        "pv_tomorrow_entity": "sensor.pv_tomorrow",
        "price_entity": "sensor.price",
    }
    planner = EnergyPlanner(HomeAssistantHost(hass, None))
    result = await planner.async_plan(config, NOW)
    assert [row["production_kw"] for row in result["pv_production"]] == [1, 3]
    assert result["prices"][0]["eur_per_kwh"] == 0
    result = await planner.async_plan(config, NOW + timedelta(minutes=2))
    assert result["sources"]["price_entity"] == "unavailable"
    result = await planner.async_plan(config, NOW + timedelta(hours=5))
    assert result["sources"]["pv_tomorrow_entity"] == "unavailable"
    put(
        hass,
        "sensor.price",
        0,
        {
            "unit_of_measurement": "EUR/kWh",
            "dataCorrect": False,
            "today": [{"total": -1}] * 96,
        },
    )
    result = await planner.async_plan(config, NOW)
    assert result["sources"]["price_entity"] == "invalid_data"
    assert result["prices"] == []
    put(hass, "sensor.price", 0, {"today": [{"total": -1}] * 96})
    result = await planner.async_plan(config, NOW)
    assert result["sources"]["price_entity"] == "invalid_unit"


async def test_weather_timeout_is_bounded(hass):
    from unittest.mock import patch

    put(
        hass,
        "weather.test",
        "cloudy",
        {"temperature": 10, "temperature_unit": "°C"},
        NOW - timedelta(hours=2),
    )
    with (
        patch.object(type(hass.services), "async_call", side_effect=TimeoutError),
        patch(
            "custom_components.climatiq.energy_plan.asyncio.timeout",
            wraps=__import__("asyncio").timeout,
        ) as timeout,
    ):
        result = await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(
            {"weather_entity": "weather.test"}, NOW
        )
    timeout.assert_called_once_with(10)
    assert result["current_weather_c"] == 10
    assert "hourly_weather_unavailable" in result["reasons"]
