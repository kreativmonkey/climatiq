"""HA trip controls, persistence and absolute-time expiry."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.climatiq import trip
from integration_tests.test_fan_native import fan_plant as fan_plant


def entity(hass, entry, domain, key):
    return er.async_get(hass).async_get_entity_id(
        domain, "climatiq", f"{entry.entry_id}_trip_{key}"
    )


async def change(hass, entry, key, value):
    domain, service, field = {
        "mode": ("select", "select_option", "option"),
        "return_ts": ("datetime", "set_value", "datetime"),
    }.get(key, ("number", "set_value", "value"))
    await hass.services.async_call(
        domain,
        service,
        {"entity_id": entity(hass, entry, domain, key), field: value},
        blocking=True,
    )


async def test_trip_controls(hass, fan_plant):
    entry, writes, *_ = fan_plant
    eid = entry.entry_id
    assert trip.settings(hass, eid) == trip.DEFAULTS
    with pytest.raises(ServiceValidationError):
        await change(hass, entry, "mode", "vacation")
    future = dt_util.utcnow() + timedelta(days=42)
    await change(hass, entry, "return_ts", future.isoformat())
    assert trip.settings(hass, eid)["mode"] == "home"
    await change(hass, entry, "mode", "vacation")
    await asyncio.gather(
        change(hass, entry, "floor_c", 17.5),
        change(hass, entry, "max_recovery_minutes", 123),
    )
    expected = dict(
        mode="vacation",
        return_ts=future.timestamp(),
        floor_c=17.5,
        max_recovery_minutes=123,
    )
    assert trip.settings(hass, eid) == expected
    assert await trip.trip_store(hass, eid).async_load() == expected
    await hass.config_entries.async_reload(eid)
    assert trip.settings(hass, eid) == expected
    await change(hass, entry, "mode", "home")
    assert (
        hass.states.get(entity(hass, entry, "datetime", "return_ts")).state == "unknown"
    )
    await change(hass, entry, "mode", "away")
    assert trip.settings(hass, eid) == dict(expected, mode="away", return_ts=None)
    assert not writes


@pytest.mark.parametrize("offline", [True, False])
async def test_expiry(hass, fan_plant, freezer, offline):
    entry, *_ = fan_plant
    eid = entry.entry_id
    future = dt_util.utcnow() + timedelta(seconds=10)
    await change(hass, entry, "return_ts", future)
    await change(hass, entry, "mode", "vacation")
    if offline:
        assert await hass.config_entries.async_unload(eid)
    freezer.move_to(future)
    assert trip.settings(hass, eid) == trip.DEFAULTS
    if offline:
        assert await hass.config_entries.async_setup(eid)
    else:
        async_fire_time_changed(hass, future)
    await hass.async_block_till_done()
    assert hass.states.get(entity(hass, entry, "select", "mode")).state == "home"
    assert (
        hass.states.get(entity(hass, entry, "datetime", "return_ts")).state == "unknown"
    )
    assert await trip.trip_store(hass, eid).async_load() == trip.DEFAULTS
    await change(hass, entry, "return_ts", future + timedelta(days=1))
    assert trip.settings(hass, eid)["mode"] == "home"


async def test_invalid_and_failed_writes(hass, fan_plant):
    entry, *_ = fan_plant
    for key, value in [
        ("floor_c", 15),
        ("max_recovery_minutes", 17.5),
        ("return_ts", dt_util.utcnow()),
    ]:
        with pytest.raises(ServiceValidationError):
            await change(hass, entry, key, value)
    with patch.object(trip.Store, "async_save"), pytest.raises(HomeAssistantError):
        await change(hass, entry, "mode", "away")
    assert trip.settings(hass, entry.entry_id) == trip.DEFAULTS


async def test_local_time_and_explicit_offsets(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2030-03-30 12:00:00+00:00")
    with pytest.raises(ServiceValidationError):
        await change(hass, entry, "return_ts", "2030-03-31 02:30:00")
    for local, utc in [
        ("2030-03-31 03:30:00", "2030-03-31T01:30:00+00:00"),
        ("2030-10-27T02:30:00+02:00", "2030-10-27T00:30:00+00:00"),
        ("2030-10-27T02:30:00+01:00", "2030-10-27T01:30:00+00:00"),
    ]:
        await change(hass, entry, "return_ts", local)
        assert (
            hass.states.get(entity(hass, entry, "datetime", "return_ts")).state == utc
        )


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {"native_control": False, "fan_control": False}}],
    indirect=True,
)
async def test_no_controls_without_native(hass, fan_plant):
    entry, *_ = fan_plant
    assert trip.settings(hass, entry.entry_id) == trip.DEFAULTS
    assert not any(
        e.domain in {"number", "datetime", "select"}
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    )


@pytest.mark.parametrize(
    "broken",
    [
        {"return_ts": None},
        {"return_ts": "bad", "mode": "away"},
        {"return_ts": False},
        {"floor_c": 25},
    ],
)
async def test_invalid_store_falls_back_to_home(hass, fan_plant, broken):
    entry, *_ = fan_plant
    store = trip.trip_store(hass, entry.entry_id)
    await store.async_save(
        dict(
            trip.DEFAULTS,
            mode="vacation",
            return_ts=dt_util.utcnow().timestamp() + 86400,
        )
        | broken
    )
    await hass.config_entries.async_reload(entry.entry_id)
    assert trip.settings(hass, entry.entry_id) == trip.DEFAULTS
    assert await store.async_load() == trip.DEFAULTS


async def test_reschedule_and_cancel(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    first = dt_util.utcnow() + timedelta(seconds=5)
    second = first + timedelta(seconds=10)
    await change(hass, entry, "mode", "away")
    await change(hass, entry, "return_ts", first)
    await change(hass, entry, "return_ts", second)
    freezer.move_to(first)
    async_fire_time_changed(hass, first)
    await hass.async_block_till_done()
    assert trip.settings(hass, entry.entry_id)["mode"] == "away"
    await change(hass, entry, "mode", "home")
    await change(hass, entry, "mode", "away")
    freezer.move_to(second)
    async_fire_time_changed(hass, second)
    await hass.async_block_till_done()
    assert trip.settings(hass, entry.entry_id) == dict(trip.DEFAULTS, mode="away")
    await hass.config_entries.async_remove(entry.entry_id)
    assert await trip.trip_store(hass, entry.entry_id).async_load() is None
