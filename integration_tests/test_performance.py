"""HA service, sensor lifecycle and plant isolation with a simulated Recorder."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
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
        if call.data["period"] == "hour":
            return {"statistics": {}}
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
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sorted(call["period"] for call in calls) == [
        "5minute",
        "5minute",
        "hour",
        "hour",
    ]
    first = metrics(hass, one)
    second = metrics(hass, two)
    assert len(first) == 12 and len(second) == 10
    assert first["plant_activity"].state == "uncertain"
    assert "plant_activity" not in second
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
    assert len(calls) == 4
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
    assert len(metrics(hass, two)) == 10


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
    await hass.async_block_till_done(wait_background_tasks=True)
    states = metrics(hass, entry)
    assert states["intensity_today"].state == "unknown"
    assert states["savings_7d"].state == "unknown"
    status = "recorder_error" if failure == "exception" else "recorder_unavailable"
    assert states["savings_7d"].attributes["comparison_quality"] == status
    assert float(states["power"].state) == 810
    assert all(sensor.native_value == "within" for sensor in hass.data["climatiq"])
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("extend", [False, True])
async def test_heating_comparison_refreshes_in_background_and_tracks_area(
    hass, enable_custom_integrations, freezer, extend
):
    freezer.move_to("2026-01-15T12:00:00+00:00")
    calls = []
    hourly_read_ready = asyncio.Event()

    async def recorder(call):
        calls.append(call.data)
        meter, outdoor = call.data["statistic_ids"]
        source = {meter: [], outdoor: []}
        if call.data["period"] == "hour":
            await hourly_read_ready.wait()
            start = call.data["start_time"]
            end = call.data["end_time"]
            assert end - start == timedelta(days=63, hours=1)
            assert call.data["units"] == {"energy": "kWh", "temperature": "°C"}
            total = 100.0
            while start < end:
                finish = start + timedelta(hours=1)
                load = 8.0 if start >= end - timedelta(days=7) else 6.0 + start.day % 5
                if extend and end - timedelta(days=35) <= start < end - timedelta(
                    days=7
                ):
                    load += 6
                total += (load * 0.9 if start >= end - timedelta(days=7) else load) / 24
                interval = {"start": start.isoformat(), "end": finish.isoformat()}
                source[meter].append({**interval, "sum": total})
                source[outdoor].append({**interval, "mean": 22.0 - load})
                start = finish
        return {"statistics": source}

    hass.services.async_register(
        "recorder", "get_statistics", recorder, supports_response=SupportsResponse.ONLY
    )
    entry = installation("one")
    await setup(hass, entry)
    assert metrics(hass, entry)["intensity_7d"].state == "unknown"
    hourly_read_ready.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [call["period"] for call in calls] == ["5minute", "hour"]

    states = metrics(hass, entry)
    assert float(states["intensity_7d"].state) == 0.9
    assert float(states["counterfactual_energy_7d"].state) == 56
    assert float(states["savings_7d"].state) == 10
    attrs = states["savings_7d"].attributes
    assert attrs["measured_energy_7d"] == 50.4
    assert attrs["savings_kwh_7d"] == 5.6
    assert attrs["comparison_quality"] == "estimated"
    assert attrs["comparison_start"] == "2026-01-08"
    assert attrs["comparison_end"] == "2026-01-15"
    assert attrs["baseline_days"] == (56 if extend else 28)
    assert states["area_intensity_7d"].state == "unknown"

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "heated_area_m2": 90}
    )
    async_dispatcher_send(hass, f"climatiq_area_{entry.entry_id}")
    await hass.async_block_till_done()
    area = metrics(hass, entry)["area_intensity_7d"]
    assert float(area.state) == 10
    assert area.attributes["heated_area_m2"] == 90
    assert len(calls) == 2
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_single_source_only(hass, enable_custom_integrations):
    entry = installation("one", outdoor_temperature=None, power_sensor=None)
    await setup(hass, entry)
    assert set(metrics(hass, entry)) == {"energy_today", "energy_yesterday"}
    weather = installation("two", energy_sensor=None, power_sensor=None)
    await setup(hass, weather)
    assert set(metrics(hass, weather)) == {"degree_days_today", "degree_days_yesterday"}


async def test_activity_source_priority_and_snapshot_isolation(
    hass, enable_custom_integrations, freezer
):
    freezer.move_to("2026-01-15T12:00:00+00:00")
    one = installation(
        "one",
        compressor_running="binary_sensor.motor",
        compressor_frequency="sensor.hz",
        defrost_active="binary_sensor.defrost",
        outdoor_humidity="sensor.rh",
    )
    for i in range(2):
        hass.states.async_set(f"climate.one{i}", "heat")
    hass.states.async_set("binary_sensor.motor", "off")
    hass.states.async_set("binary_sensor.defrost", "on")
    hass.states.async_set(
        "sensor.hz", "50", {"device_class": "frequency", "unit_of_measurement": "Hz"}
    )
    hass.states.async_set("sensor.outdoor", "2", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.rh", "95", {"unit_of_measurement": "%"})
    power(hass, "0.734", "kW")
    await setup(hass, one)
    activity = metrics(hass, one)["plant_activity"]
    assert activity.state == "idle"
    assert activity.attributes["compressor_source"] == "sensor"
    assert activity.attributes["defrost_state"] == "active"
    hass.states.async_set("binary_sensor.motor", "unavailable")
    hass.states.async_set("binary_sensor.defrost", "unknown")
    coordinator = one.runtime_data
    with (
        patch(
            "custom_components.climatiq.coordinator.assess",
            return_value=(["within", "within"], 0.26),
        ) as assess,
        patch.object(
            coordinator.estimator, "update", wraps=coordinator.estimator.update
        ) as observe,
    ):
        await coordinator.async_refresh()
        observe.assert_called_once()
        assert observe.call_args.kwargs["power_w"] == 734
        assert observe.call_args.kwargs["rate"] == 0.26
        assert observe.call_args.kwargs["heating"] is True
        assert set(assess.call_args.args[-1]) == {"outdoor_c", "humidity_pct", "units"}
        activity = metrics(hass, one)["plant_activity"]
        assert activity.state == "running"
        assert activity.attributes["compressor_source"] == "frequency"
        assert activity.attributes["defrost_source"] != "sensor"
        freezer.tick(timedelta(minutes=11))
        hass.states.async_set("climate.one1", "cool")
        await coordinator.async_refresh()
        for key in ("power_w", "power_at", "running", "defrost", "rate", "heating"):
            assert observe.call_args.kwargs[key] is None
        assert metrics(hass, one)["plant_activity"].state == "uncertain"
        observe.side_effect = ValueError("broken estimator")
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert "duty_fraction" not in metrics(hass, one)["plant_activity"].attributes
    assert await hass.config_entries.async_unload(one.entry_id)
