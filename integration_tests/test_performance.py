"""HA service, sensor lifecycle and plant isolation with a simulated Recorder."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry


def installation(name, **changes):
    return MockConfigEntry(
        domain="climatiq",
        title=name,
        data={
            "name": name,
            "url": "http://backend",
            "outdoor_temperature": "sensor.outdoor",
            "outdoor_humidity": None,
            "energy_sensor": "sensor.meter_" + name,
            "power_sensor": "sensor.power_" + name,
            "reference_c": 22,
            "units": [
                {
                    "climate": "climate." + name + str(i),
                    "temperature": None,
                    "min_c": 20,
                    "max_c": 23,
                }
                for i in range(2)
            ],
            **changes,
        },
    )


def metrics(hass, entry):
    return {
        s.attributes["climatiq_metric"]: s
        for s in hass.states.async_all("sensor")
        if s.attributes.get("climatiq_plant") == entry.entry_id
    }


async def setup(hass, entry):
    entry.add_to_hass(hass)
    with patch(
        "custom_components.climatiq.coordinator.assess",
        return_value=(["within", "within"], None),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


def power(hass, value, unit):
    hass.states.async_set(
        "sensor.power_one",
        value,
        {"device_class": "power", "unit_of_measurement": unit},
    )


async def test_two_independent_plants_and_live_power(
    hass, enable_custom_integrations, freezer
):
    freezer.move_to("2026-01-15T12:00:00+00:00")
    calls = []

    async def recorder(call):
        calls.append(call.data)
        assert call.data["period"] == "5minute"
        assert call.data["units"] == {"energy": "kWh", "temperature": "°C"}
        meter, weather = call.data["statistic_ids"]
        assert call.data["types"] == ["sum", "mean"]
        assert weather == "sensor.outdoor"
        data = {meter: [], weather: []}
        for index in range(289):
            start = call.data["start_time"] + timedelta(minutes=index * 5)
            item = {
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=5)).isoformat(),
            }
            data[meter].append(
                {
                    **item,
                    "sum": 100 + index / 288 * (12 if meter.endswith("one") else 24),
                }
            )
            data[weather].append({**item, "mean": 10})
        return {"statistics": data}

    hass.services.async_register(
        "recorder", "get_statistics", recorder, supports_response=SupportsResponse.ONLY
    )
    power(hass, "0.734", "kW")
    one = installation("one")
    two = installation("two", reference_c=20, power_sensor=None)
    await setup(hass, one)
    await setup(hass, two)
    assert len(calls) == 2
    first = metrics(hass, one)
    second = metrics(hass, two)
    assert len(first) == 7 and len(second) == 6
    assert float(first["power"].state) == 734
    assert first["power"].attributes["unit_of_measurement"] == "W"
    assert float(first["energy_yesterday"].state) == 12
    assert float(first["degree_days_yesterday"].state) == 12
    assert float(first["intensity_yesterday"].state) == 1
    assert first["intensity_yesterday"].attributes["reference_c"] == 22
    assert float(second["intensity_yesterday"].state) == 2.4
    assert len(hass.data["climatiq"]) == 4
    assert first["intensity_today"].state == "unknown"
    power(hass, "0", "W")
    await hass.async_block_till_done()
    assert float(metrics(hass, one)["power"].state) == 0
    power(hass, "nan", "W")
    await hass.async_block_till_done()
    assert metrics(hass, one)["power"].state == "unknown"
    assert len(calls) == 2
    hass.config_entries.async_update_entry(
        one,
        data={
            **one.data,
            "outdoor_temperature": None,
            "energy_sensor": None,
            "power_sensor": None,
        },
    )
    with patch(
        "custom_components.climatiq.coordinator.assess",
        return_value=(["within", "within"], None),
    ):
        assert await hass.config_entries.async_reload(one.entry_id)
        await hass.async_block_till_done()
    assert metrics(hass, one) == {}
    assert len(metrics(hass, two)) == 6


@pytest.mark.parametrize("failure", ["missing", "exception"])
async def test_no_recorder_does_not_break_comfort_or_power(
    hass, enable_custom_integrations, failure
):
    if failure == "exception":

        async def fail(call):
            raise HomeAssistantError("Recorder busy")

        hass.services.async_register(
            "recorder", "get_statistics", fail, supports_response=SupportsResponse.ONLY
        )
    power(hass, "810", "W")
    entry = installation("one")
    await setup(hass, entry)
    states = metrics(hass, entry)
    assert states["intensity_today"].state == "unknown"
    assert float(states["power"].state) == 810
    assert all(sensor.native_value == "within" for sensor in hass.data["climatiq"])
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_single_source_only(hass, enable_custom_integrations):
    entry = installation("one", outdoor_temperature=None, power_sensor=None)
    await setup(hass, entry)
    assert set(metrics(hass, entry)) == {"energy_today", "energy_yesterday"}
    weather = installation("two", energy_sensor=None, power_sensor=None)
    await setup(hass, weather)
    assert set(metrics(hass, weather)) == {"degree_days_today", "degree_days_yesterday"}
