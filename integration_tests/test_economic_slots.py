"""Synthetic economic context: coverage, causality and independent degradation."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.climatiq.ha_host import HomeAssistantHost
from custom_components.climatiq.economic_slots import slots
from custom_components.climatiq.energy_plan import EnergyPlanner

NOW = datetime(2026, 12, 15, 12, 7, tzinfo=timezone.utc)
CONFIG = {
    "price_entity": "sensor.price",
    "weather_entity": "weather.forecast",
    "pv_entity": "sensor.pv",
    "surplus_entity": "sensor.surplus",
    "base_load_kw": 1,
    "export_eur_kwh": 0.08,
}


def at(minutes):
    return (NOW + timedelta(minutes=minutes)).isoformat()


def plan():
    return {
        "generated_at": at(0),
        "sources": {key: "available" for key in CONFIG if key.endswith("entity")},
        "prices": [
            {"start": at(0), "end": at(60), "eur_per_kwh": -0.1},
            {"start": at(60), "end": at(120), "eur_per_kwh": 0.3},
        ],
        "current_weather_c": 2,
        "hourly_weather": [{"at": at(30), "temperature_c": 8}],
        "pv_production": [{"at": at(10), "production_kw": 4}],
        "current_surplus_kw": 9,
    }


def test_weighted_unaligned_prices_limit_and_purity():
    data = plan()
    data["prices"] = [
        {"start": at(-5), "end": at(5), "eur_per_kwh": -0.2},
        {"start": at(5), "end": at(65), "eur_per_kwh": 0.4},
        {"start": at(65), "end": at(125), "eur_per_kwh": 0},
    ]
    before = deepcopy(data)
    result = slots(data, CONFIG, NOW)
    assert len(result) == 8
    assert result[0]["price"] == pytest.approx(0.2)
    assert result[4]["price"] == pytest.approx(0.4 / 3)
    assert data == before
    assert set(result[0]) == {"price", "outdoor_c", "solar_kw"}


def test_price_gap_stops_without_fixed_fallback():
    data = plan()
    data["prices"][1]["start"] = at(61)
    result = slots(data, {**CONFIG, "fixed_eur_kwh": 0.2}, NOW)
    assert len(result) == 4
    data["prices"] = []
    assert slots(data, {**CONFIG, "fixed_eur_kwh": 0.2}, NOW) == []


@pytest.mark.parametrize("value", [-0.5, 0, 0.22, "0.3"])
def test_explicit_fixed_without_entity(value):
    result = slots({}, {"fixed_eur_kwh": value}, NOW)
    assert len(result) == 8
    assert result == [{"price": float(value), "outdoor_c": None, "solar_kw": 0}] * 8


@pytest.mark.parametrize("value", [None, True, float("nan"), float("inf"), "EUR 1"])
def test_invalid_fixed(value):
    assert slots({}, {"fixed_eur_kwh": value}, NOW) == []


def test_weather_forward_only_and_no_carry_through_gap():
    data = plan()
    result = slots(data, CONFIG, NOW)
    assert [row["outdoor_c"] for row in result] == [2, 2, 8, 8, 8, 8, None, None]
    data["current_weather_c"] = None
    assert slots(data, CONFIG, NOW)[0]["outdoor_c"] is None
    data["hourly_weather"] = [{"at": at(-61), "temperature_c": 42}]
    assert all(row["outdoor_c"] is None for row in slots(data, CONFIG, NOW))


def test_weather_weighted_at_boundary():
    data = plan()
    data["hourly_weather"][0]["at"] = at(5)
    assert slots(data, CONFIG, NOW)[0]["outdoor_c"] == pytest.approx(6)


def test_partial_pv_zero_uncovered_base_load_no_double_count():
    result = slots(plan(), CONFIG, NOW)
    assert [row["solar_kw"] for row in result] == [1, 3, 2, 0, 0, 0, 0, 0]
    assert slots({**plan(), "current_surplus_kw": 0}, CONFIG, NOW)[0]["solar_kw"] == 0
    data = plan()
    data["pv_production"] = []
    assert [row["solar_kw"] for row in slots(data, CONFIG, NOW)] == [
        9,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    ]


@pytest.mark.parametrize("removed", ["export_eur_kwh", "base_load_kw", "pv_entity"])
def test_pv_requires_explicit_settings(removed):
    config = {key: value for key, value in CONFIG.items() if key != removed}
    data = plan()
    data["current_surplus_kw"] = None
    assert all(row["solar_kw"] == 0 for row in slots(data, config, NOW))


@pytest.mark.parametrize("key", ["weather_entity", "pv_entity", "surplus_entity"])
def test_optional_source_failure_keeps_prices(key):
    data = plan()
    data["sources"][key] = "invalid_unit"
    result = slots(data, CONFIG, NOW)
    assert len(result) == 8
    if key == "weather_entity":
        assert all(row["outdoor_c"] is None for row in result)
    if key == "pv_entity":
        assert result[1]["solar_kw"] == 0


@pytest.mark.parametrize("generated", [at(1), at(-91), "bad", "2026-12-15T12:07:00"])
def test_obsolete_or_invalid_plan_cannot_supply_dynamic_prices(generated):
    data = plan()
    data["generated_at"] = generated
    assert slots(data, CONFIG, NOW) == []
    result = slots(data, {**CONFIG, "price_entity": None, "fixed_eur_kwh": 0.2}, NOW)
    assert len(result) == 8
    if generated != at(-91):
        assert all(row["solar_kw"] == 0 and row["outdoor_c"] is None for row in result)


def test_current_surplus_expires_independently_and_negative_surplus_clamped():
    data = plan()
    data["generated_at"] = at(-31)
    data["pv_production"] = []
    assert slots(data, CONFIG, NOW)[0]["solar_kw"] == 0
    data["generated_at"] = at(0)
    data["current_surplus_kw"] = -1
    assert slots(data, CONFIG, NOW)[0]["solar_kw"] == 0


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), None])
def test_invalid_price_values_stop(bad):
    data = plan()
    data["prices"][0]["eur_per_kwh"] = bad
    assert slots(data, CONFIG, NOW) == []


def test_ambiguous_intervals_not_double_counted():
    data = plan()
    data["prices"].append(dict(data["prices"][0]))
    assert slots(data, CONFIG, NOW) == []
    data = plan()
    data["pv_production"].append({"at": at(15), "production_kw": 100})
    data["current_surplus_kw"] = None
    assert all(row["solar_kw"] == 0 for row in slots(data, CONFIG, NOW))


def test_naive_and_non_utc_caller_rejected():
    for now in (
        NOW.replace(tzinfo=None),
        NOW.astimezone(timezone(timedelta(hours=1))),
        None,
    ):
        with pytest.raises(ValueError):
            slots(plan(), CONFIG, now)


async def test_real_planner_contract_units(hass):
    hass.states.async_set(
        "sensor.price",
        "0",
        {
            "unit_of_measurement": "EUR/kWh",
            "data": [{"start": at(0), "end": at(60), "total": -0.2}],
        },
    )
    hass.states.get("sensor.price").last_reported = NOW
    hass.states.async_set("sensor.surplus", "1500", {"unit_of_measurement": "W"})
    hass.states.get("sensor.surplus").last_reported = NOW
    data = await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(CONFIG, NOW)
    result = slots(data, CONFIG, NOW)
    assert len(result) == 4
    assert result[0] == {"price": -0.2, "outdoor_c": None, "solar_kw": 1.5}
    hass.states.async_set("sensor.price", "0", {"unit_of_measurement": "ct/kWh"})
    hass.states.get("sensor.price").last_reported = NOW
    assert (
        slots(
            await EnergyPlanner(HomeAssistantHost(hass, None)).async_plan(CONFIG, NOW),
            CONFIG,
            NOW,
        )
        == []
    )


@pytest.mark.parametrize("microseconds", [1, 123000, 999999])
def test_fractional_utc_clock_exact_coverage(microseconds):
    now = NOW + timedelta(microseconds=microseconds)
    data = plan()
    # Ten adjacent pieces in the first slot, with sub-second boundaries.
    boundaries = [
        now + timedelta(seconds=90 * i, microseconds=i * 37) for i in range(10)
    ]
    boundaries.append(now + timedelta(minutes=15))
    data["prices"] = [
        {"start": left.isoformat(), "end": right.isoformat(), "eur_per_kwh": 0.2}
        for left, right in zip(boundaries, boundaries[1:])
    ]
    result = slots(data, CONFIG, now)
    assert len(result) == 1
    assert result[0]["price"] == pytest.approx(0.2)
    # An actual microsecond gap must still stop the sequence.
    data["prices"][3]["start"] = (boundaries[3] + timedelta(microseconds=1)).isoformat()
    assert slots(data, CONFIG, now) == []


def test_nested_overlaps_reject_all_affected_intervals():
    data = plan()
    data["prices"] = [
        {"start": at(0), "end": at(60), "eur_per_kwh": 1},
        {"start": at(5), "end": at(10), "eur_per_kwh": 2},
        {"start": at(15), "end": at(20), "eur_per_kwh": 3},
    ]
    assert slots(data, CONFIG, NOW) == []


@pytest.mark.parametrize(("power", "expected"), [(730, 0.93), (None, 0.2), (4000, 3)])
def test_surplus_before_ac_draw(power, expected):
    data = plan()
    data.update(
        current_surplus_kw=0.2, pv_production=[{"at": at(-1), "production_kw": 4}]
    )
    result = slots(data, CONFIG, NOW, ac_power_w=power)
    assert result[0]["solar_kw"] == pytest.approx(expected)
    assert result[1]["solar_kw"] == pytest.approx(3 * 14 / 15)
