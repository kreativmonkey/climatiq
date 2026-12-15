"""Monitoring metrics use only real, bounded binary-sensor transitions."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq.monitoring import PlantMonitor


def entry():
    return MockConfigEntry(
        domain="climatiq",
        title="test",
        data={
            "compressor_running": "binary_sensor.compressor",
            "defrost_active": "binary_sensor.defrost",
            "compressor_frequency": "sensor.frequency",
            "short_cycle_minutes": 10,
        },
    )


async def test_monitoring_ignores_restart_and_counts_bounded_intervals(
    hass: HomeAssistant,
):
    config_entry = entry()
    config_entry.add_to_hass(hass)
    monitor = PlantMonitor(hass, config_entry)
    hass.states.async_set("binary_sensor.compressor", "unknown")
    hass.states.async_set("binary_sensor.defrost", "unknown")
    hass.states.async_set("sensor.frequency", "unknown")
    await monitor.async_start()
    assert monitor.data.starts is None
    hass.states.async_set("binary_sensor.compressor", "off")
    hass.states.async_set("binary_sensor.compressor", "on")
    await hass.async_block_till_done()
    monitor.data.compressor_on_since -= timedelta(minutes=5)
    hass.states.async_set("binary_sensor.compressor", "off")
    await hass.async_block_till_done()
    assert monitor.data.starts == 1
    assert monitor.data.short_cycles == 1
    assert monitor.data.runtime_s == pytest.approx(300)


async def test_monitoring_defrost_and_frequency_are_optional_values(
    hass: HomeAssistant,
):
    config_entry = entry()
    config_entry.add_to_hass(hass)
    monitor = PlantMonitor(hass, config_entry)
    hass.states.async_set("binary_sensor.defrost", "off")
    hass.states.async_set(
        "sensor.frequency",
        "42",
        {"device_class": "frequency", "unit_of_measurement": "Hz"},
    )
    await monitor.async_start()
    hass.states.async_set("binary_sensor.defrost", "on")
    await hass.async_block_till_done()
    monitor.data.defrost_on_since -= timedelta(minutes=3)
    hass.states.async_set("binary_sensor.defrost", "off")
    await hass.async_block_till_done()
    assert monitor.data.defrost_s == pytest.approx(180)
    assert monitor.data.frequency_hz == 42


async def test_monitoring_does_not_integrate_unavailable_gap_or_fake_start(
    hass: HomeAssistant,
):
    config_entry = entry()
    config_entry.add_to_hass(hass)
    hass.states.async_set("binary_sensor.compressor", "on")
    monitor = PlantMonitor(hass, config_entry)
    await monitor.async_start()
    assert monitor.data.starts == 0
    hass.states.async_set("binary_sensor.compressor", "unavailable")
    await hass.async_block_till_done()
    measured = monitor.data.runtime_s
    hass.states.async_set("binary_sensor.compressor", "on")
    await hass.async_block_till_done()
    monitor.data.compressor_on_since -= timedelta(minutes=5)
    hass.states.async_set("binary_sensor.compressor", "off")
    await hass.async_block_till_done()
    assert monitor.data.starts == 0
    assert monitor.data.runtime_s == pytest.approx(measured + 300)
    assert monitor.data.short_cycles == 0
    assert monitor.data.stable_s == 0


async def test_partial_run_at_restart_and_interrupted_long_run(hass, freezer):
    freezer.move_to("2026-01-15T12:00:00+00:00")
    config = entry()
    config.add_to_hass(hass)
    name = "binary_sensor.compressor"
    hass.states.async_set(name, "on")
    monitor = PlantMonitor(hass, config)
    await monitor.async_start()
    freezer.tick(timedelta(minutes=2))
    hass.states.async_set(name, "off")
    await hass.async_block_till_done()
    assert monitor.data.short_cycles == monitor.data.starts == 0
    hass.states.async_set(name, "on")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=14))
    assert monitor.current_stable_s == 240
    hass.states.async_set(name, "unavailable")
    await hass.async_block_till_done()
    assert monitor.data.stable_s == 240
    assert monitor.data.runtime_s == 960
    assert monitor.data.starts == 1
    assert monitor.data.short_cycles == 0


async def test_monitoring_entities_are_registered_and_unknown_is_not_zero(
    hass: HomeAssistant, enable_custom_integrations
):
    config_entry = MockConfigEntry(
        domain="climatiq",
        title="registered",
        data={
            "name": "registered",
            "url": "http://backend",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "energy_sensor": None,
            "power_sensor": None,
            "compressor_running": "binary_sensor.compressor",
            "defrost_active": "binary_sensor.defrost",
            "compressor_frequency": "sensor.frequency",
            "short_cycle_minutes": 10,
            "units": [
                {
                    "climate": "climate.registered",
                    "temperature": None,
                    "min_c": 20,
                    "max_c": 23,
                }
            ],
        },
    )
    config_entry.add_to_hass(hass)
    hass.states.async_set("binary_sensor.compressor", "unknown")
    hass.states.async_set("binary_sensor.defrost", "unknown")
    hass.states.async_set("sensor.frequency", "unknown")
    with patch(
        "custom_components.climatiq.coordinator.assess",
        return_value=(["unknown"], None),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    monitor_states = [
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("climatiq_metric")
        in {
            "starts",
            "runtime_s",
            "short_cycles",
            "stable_s",
            "defrost_s",
            "frequency_hz",
        }
    ]
    assert {state.attributes["climatiq_metric"] for state in monitor_states} == {
        "starts",
        "runtime_s",
        "short_cycles",
        "stable_s",
        "defrost_s",
        "frequency_hz",
    }
    assert all(state.state == "unknown" for state in monitor_states)
    frequency = next(
        state
        for state in monitor_states
        if state.attributes["climatiq_metric"] == "frequency_hz"
    )
    assert frequency.attributes["device_class"] == "frequency"
    assert frequency.attributes["state_class"] == "measurement"
