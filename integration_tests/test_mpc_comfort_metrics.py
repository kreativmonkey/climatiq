"""Exercise elapsed-time accounting, sensor discovery and local persistence."""

from datetime import timedelta
import logging

import pytest
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq.comfort_metrics import (
    ComfortHistory,
    ComfortMetrics,
    Sample,
    comfort_metrics_store,
)
from integration_tests.test_fan_native import (
    ROOM,
    ROOM_ATTRS,
    fan_plant as fan_plant,
    refresh,
)


@pytest.mark.parametrize("mode", ["home", "away"])
def test_use_real_elapsed_time_clip_window_and_end_streaks_at_gaps(mode):
    start = 100_000
    history = ComfortHistory()
    cold = Sample(mode, 2, 0, start + 75)
    warm = Sample(mode, 0, 0, start + 1000)
    hot = Sample(mode, 0, 1, start + 1000)
    history.observe(start, cold)
    history.observe(start + 60, cold)
    history.observe(start + 80, warm)  # Previous temperature was valid until +75.
    history.observe(start + 120, hot)
    history.observe(start + 170, hot)
    history.observe(start + 300, warm)  # Poll gap, no observation credited.
    history.observe(start + 360, None)  # Missing measurement breaks the streak.
    values = history.summarize(start + 360)[mode]
    assert values.observed == 165
    assert values.within == 40
    assert values.cold == 150
    assert values.hot == 50
    assert values.longest_cold == 75
    assert history.summarize(start + 86415)[mode].longest_cold == 60


async def test_shared_probe_uniqueness_coverage_and_model_quality(hass, freezer):
    data = {
        "units": [
            {"climate": "climate.one", "temperature": ROOM},
            {"climate": "climate.two", "temperature": ROOM},
            {"climate": "climate.other", "temperature": "sensor.other"},
        ]
    }
    entry = MockConfigEntry(domain="climatiq", data=data)
    entry.add_to_hass(hass)
    source = DataUpdateCoordinator(
        hass, logging.getLogger(__name__), config_entry=entry, name="test"
    )
    hass.states.async_set(ROOM, "20.0", ROOM_ATTRS)
    hass.states.async_set("sensor.other", "18.0", ROOM_ATTRS)
    reference = {"min_c": 20, "max_c": 23}
    quality = {
        "quality": {"60": {"samples": 3, "mae_c": 0.6, "persistence_mae_c": 0.8}}
    }
    second_quality = {
        "quality": {"60": {"samples": 1, "mae_c": 0.2, "persistence_mae_c": 0.4}}
    }
    source.async_set_updated_data(
        [
            {**reference, "building_model": quality},
            {**reference, "min_c": 21, "building_model": quality},
            {
                **reference,
                "min_c": 18,
                "building_model": second_quality,
                "occupancy_plan": {"mode": "vacation"},
            },
        ]
    )
    metrics = ComfortMetrics(source)
    await metrics.async_start()
    freezer.tick(timedelta(seconds=60))
    source.async_set_updated_data(source.data)
    plant = metrics.data[None]
    zone = metrics.data[ROOM]["comfort_24h"]
    assert zone["home"]["within_pct"] == 0
    assert zone["home"]["cold_degree_hours"] == 0.017
    assert zone["home"]["longest_cold_minutes"] == 1
    assert zone["coverage_pct"] == 0.07
    assert plant["comfort_24h"]["home"] == zone["home"]
    assert plant["comfort_24h"]["away"]["within_pct"] == 100
    assert plant["comfort_24h"]["coverage_pct"] == 0.07
    assert plant["building_model_60m"] == {
        "horizon_minutes": 60,
        "samples": 4,
        "mae_c": 0.5,
        "persistence_mae_c": 0.7,
    }
    freezer.tick(timedelta(seconds=300))
    source.async_set_updated_data(source.data)
    freezer.tick(timedelta(seconds=30))
    source.async_set_updated_data(source.data)
    assert metrics.data[None] == plant  # Stale unchanged reports add no coverage.
    await metrics._save()
    assert await comfort_metrics_store(hass, entry.entry_id).async_load() is not None
    await entry._async_process_on_unload(hass)


async def test_native_sensors_persist_but_restart_does_not_join_intervals(
    hass, fan_plant, freezer
):
    entry, commands, *_ = fan_plant

    def plant_metric(name):
        return next(
            state
            for state in hass.states.async_all("sensor")
            if state.attributes.get("climatiq_metric") == name
            and state.attributes["scope"] == "plant"
        )

    assert plant_metric("comfort_24h").state == "unknown"
    assert plant_metric("building_model_60m").state == "unknown"
    freezer.tick(timedelta(seconds=30))
    await refresh(hass, entry)
    assert plant_metric("comfort_24h").attributes["home"]["longest_cold_minutes"] == 0.5
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(seconds=30))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert plant_metric("comfort_24h").attributes["home"]["longest_cold_minutes"] == 0.5
    freezer.tick(timedelta(seconds=30))
    await refresh(hass, entry)
    assert plant_metric("comfort_24h").attributes["home"]["longest_cold_minutes"] == 0.5
    assert plant_metric("comfort_24h").attributes["home"]["observed_hours"] == 0.017
    assert "away" in plant_metric("comfort_24h").state_info["unrecorded_attributes"]
    assert not commands
    await hass.config_entries.async_remove(entry.entry_id)
    assert await comfort_metrics_store(hass, entry.entry_id).async_load() is None


async def test_plausibly_quiet_room_still_counts(hass, freezer):
    entry = MockConfigEntry(domain="climatiq", data={"units": []})
    entry.add_to_hass(hass)
    source = DataUpdateCoordinator(
        hass, logging.getLogger(__name__), config_entry=entry, name="test"
    )
    metrics = ComfortMetrics(source)
    hass.states.async_set(ROOM, "20.0", ROOM_ATTRS)
    freezer.tick(timedelta(hours=1))
    now = hass.states.get(ROOM).last_reported.timestamp() + 3600
    quiet = {
        "min_c": 20,
        "max_c": 23,
        "room_sensor_quality": {
            "status": "stable",
            "silence": "plausible",
            "typical_interval_s": 100,
            "quiet_max_s": 4050,
        },
    }
    assert metrics._sample(ROOM, [quiet], now) is not None
    quiet["room_sensor_quality"]["silence"] = "none"
    assert metrics._sample(ROOM, [quiet], now) is None
