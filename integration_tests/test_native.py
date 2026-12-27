"""Exercise native control through HA lifecycle, coordinator and service registry."""

import asyncio
import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from app.control import control
from custom_components.climatiq.ha_host import HomeAssistantHost
from custom_components.climatiq import api

CLIMATE = "climate.native_test"
ROOM = "sensor.native_room"
ATTRS = {
    "temperature": 22,
    "current_temperature": 19,
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "supported_features": 1,
    "fan_mode": "low",
}


@pytest.fixture
async def plant(hass, enable_custom_integrations, request):
    writes = []
    requests = []

    async def set_temperature(call):
        writes.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    hass.states.async_set(CLIMATE, "heat", ATTRS)
    hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
    extra = getattr(request, "param", {})
    if extra:
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    entry = MockConfigEntry(
        domain="climatiq",
        title="Native test",
        data={
            "name": "Native test",
            "url": "http://backend",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "native_control": True,
            "units": [
                {
                    "climate": CLIMATE,
                    "temperature": ROOM,
                    "min_c": 20,
                    "max_c": 24,
                    **extra,
                }
            ],
        },
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {"service": "climatiq", "api": 1, "full_range": True}
        if path == "assess":
            return {"comfort": ["below"], "defrost_per_hour": None}
        assert path == "control"
        requests.append(copy.deepcopy(payload))
        return control(payload)

    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert writes == []
        yield entry, writes, requests


async def refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def seed(entry):
    now = dt_util.utcnow()
    samples = entry.runtime_data.samples[CLIMATE]
    samples.clear()
    samples.extend(
        [(now - timedelta(seconds=120), 19), (now - timedelta(seconds=60), 19)]
    )


async def test_setup_then_one_successful_write_and_readback(hass, plant):
    entry, writes, requests = plant
    await refresh(hass, entry)
    assert writes == []
    seed(entry)
    await refresh(hass, entry)
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
    controller = entry.runtime_data.native
    assert controller.data["pending"]["settings"][1] == 22.5
    assert await controller.store.async_load() == controller.data
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert controller.data["pending"] is None
    assert CLIMATE not in controller.data["paused"]
    await refresh(hass, entry)
    assert len(writes) == 1
    assert requests[-1]["units"][0]["blocked"] is True
    controller.data["next_at"] = (dt_util.utcnow() - timedelta(seconds=1)).isoformat()
    await refresh(hass, entry)
    assert writes[-1] == {"entity_id": CLIMATE, "temperature": 23.0}
    assert len(writes) == 2


@pytest.mark.parametrize("manual_target", [22.5, 23])
async def test_restart_does_not_own_unconfirmed_temperature(hass, plant, manual_target):
    entry, writes, _ = plant
    seed(entry)
    await refresh(hass, entry)
    controller = entry.runtime_data.native
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
    assert (await controller.store.async_load())["pending"]["settings"][1] == 22.5

    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_set(CLIMATE, "unavailable")
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # A user can select the same target as the interrupted command. The first
    # complete report of the new session cannot establish who set that target.
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": manual_target})
    await hass.async_block_till_done()
    controller = entry.runtime_data.native
    assert controller.data["pending"] is None
    assert controller.data["observed"][CLIMATE][1] == manual_target
    if manual_target != 22.5:
        assert CLIMATE in controller.data["paused"]
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]


async def test_manual_pause_persists_reload_and_resume_action(hass, plant):
    entry, writes, _ = plant
    await refresh(hass, entry)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    until = entry.runtime_data.native.status(CLIMATE)[1]
    assert until is not None
    assert entry.runtime_data.native.status(CLIMATE)[0] == "paused"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, entry)
    controller = entry.runtime_data.native
    assert controller.status(CLIMATE) == ("paused", until)
    sensor = next(
        sensor
        for sensor in hass.data["climatiq"]
        if sensor.coordinator.config_entry is entry
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climatiq",
            "resume",
            {"entity_id": sensor.entity_id, "pause_until": "2000-01-01T00:00:00Z"},
            blocking=True,
        )
    await hass.services.async_call(
        "climatiq",
        "resume",
        {"entity_id": sensor.entity_id, "pause_until": until},
        blocking=True,
    )
    assert controller.status(CLIMATE) == ("active", None)
    assert CLIMATE not in (await controller.store.async_load())["paused"]
    assert writes == []


@pytest.fixture
async def restart_native(hass, plant, freezer):
    """Restart only the adapter, retaining its real HA storage and event path."""
    from custom_components.climatiq.native import NativeControl

    entry, writes, _ = plant
    await entry.runtime_data.native.stop()
    # Exercise the manual-off hold path as well as ordinary manual pauses.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": [CLIMATE]}
    )
    hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    for service in ("set_hvac_mode", "set_fan_mode", "turn_on", "turn_off"):

        async def record(call):
            writes.append({"service": call.service, **dict(call.data)})

        hass.services.async_register("climate", service, record)

    async def restart(saved, initial, paused):
        start = dt_util.utcnow()
        until = (start + timedelta(minutes=20)).isoformat() if paused else None
        controller = NativeControl(HomeAssistantHost(hass, entry), entry)
        await controller.store.async_save(
            {
                "observed": {CLIMATE: saved},
                "paused": {CLIMATE: until} if paused else {},
                "pending": None,
                "next_at": None,
            }
        )
        hass.states.async_set(
            CLIMATE,
            initial,
            {**ATTRS, "temperature": None, "fan_mode": "auto"},
        )
        await hass.async_block_till_done()
        await controller.load()
        entry.runtime_data.native = controller
        controller.start()

        async def report(seconds, mode, target, fan):
            freezer.move_to(start + timedelta(seconds=seconds))
            hass.states.async_set(
                CLIMATE,
                mode,
                {**ATTRS, "temperature": target, "fan_mode": fan},
            )
            await hass.async_block_till_done()
            await refresh(hass, entry)

        return controller, until, report

    yield restart, writes
    await entry.runtime_data.native.stop()


@pytest.mark.parametrize("saved", [["heat", 23, "20%"], ["off", 20, "20%"]])
@pytest.mark.parametrize("initial", ["unavailable", "off"])
@pytest.mark.parametrize("paused", [False, True])
async def test_restart_partial_settings_do_not_create_manual_pause(
    restart_native, saved, initial, paused
):
    restart, writes = restart_native
    controller, until, report = await restart(saved, initial, paused)
    expected_paused = {CLIMATE: until} if paused else {}
    phases = [
        (5, "off", None, "auto"),
        (10, "off", saved[1], "auto"),
        (15, saved[0], saved[1], "auto"),
        (20, *saved),
    ]
    observations = [(copy.deepcopy(controller.data), list(writes))]
    for phase in phases:
        await report(*phase)
        if phase[0] < 20:
            assert CLIMATE not in controller.allowed
        observations.append((copy.deepcopy(controller.data), list(writes)))
    # Check that the exact original settings survive the full grace period.
    await report(66, *saved)
    observations.append((copy.deepcopy(controller.data), list(writes)))
    for data, sent in observations:
        assert data["paused"] == expected_paused
        assert not data.get("held", {}).get(CLIMATE)
        assert data["pending"] is None
        assert sent == []
    assert controller.data["observed"][CLIMATE] == saved


@pytest.mark.parametrize("saved", [["heat", 23, "20%"], ["off", 20, "20%"]])
@pytest.mark.parametrize("initial", ["unavailable", "off"])
async def test_restart_persistent_real_change_still_gets_manual_pause(
    restart_native, saved, initial
):
    restart, writes = restart_native
    controller, _, report = await restart(saved, initial, False)
    # A complete, stable but genuinely different setting must not be ignored
    # indefinitely. It is not manual-off, so no indefinite hold is appropriate.
    await report(5, "heat", 24, "20%")
    await report(66, "heat", 24, "20%")
    until = controller.data["paused"].get(CLIMATE)
    assert until is not None
    assert dt_util.parse_datetime(until) > dt_util.utcnow()
    assert not controller.data.get("held", {}).get(CLIMATE)
    assert controller.data["pending"] is None
    assert writes == []


async def test_real_off_during_restore_keeps_hold(restart_native):
    restart, writes = restart_native
    controller, _, report = await restart(["heat", 23, "20%"], "unavailable", False)
    await report(5, "off", None, "auto")
    await report(10, "off", 23, "20%")
    await report(66, "off", 23, "20%")
    assert controller.data["held"][CLIMATE]
    assert controller.data["paused"][CLIMATE]
    assert not writes


async def test_missing_readback_pauses_after_deadline(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    await refresh(hass, entry)
    controller = entry.runtime_data.native
    controller.data["pending"]["expires"] = (
        dt_util.utcnow() - timedelta(seconds=1)
    ).isoformat()
    await refresh(hass, entry)
    assert controller.data["pending"] is None
    assert CLIMATE in controller.data["paused"]
    assert len(writes) == 1


async def test_backend_failure_disconnects_without_write(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    with patch.object(api, "_request", side_effect=api.BackendError):
        await refresh(hass, entry)
    assert writes == []
    # Assess failed before a control cycle; coordinator exposes failure.
    assert not entry.runtime_data.last_update_success


@pytest.mark.parametrize(
    "command",
    [
        {"index": -1, "from_c": 22, "to_c": 22.5},
        {"index": True, "from_c": 22, "to_c": 22.5},
        {"index": 1, "from_c": 22, "to_c": 22.5},
        {"index": 0, "from_c": 22, "to_c": float("nan")},
        {"index": 0, "from_c": 22, "to_c": True},
        {"index": 0, "from_c": 22, "to_c": 24},
        {"index": 0, "from_c": 21, "to_c": 21.5},
        {"index": 0, "from_c": 22, "to_c": 21.5},
        {},
        [],
    ],
)
async def test_malformed_or_unsafe_backend_command(hass, plant, command):
    entry, writes, _ = plant
    seed(entry)
    original = api._request

    async def bad(hass, url, path, payload=None, *, headers=None):
        if path == "control":
            return {"request_id": payload["request_id"], "command": command}
        return await original(hass, url, path, payload)

    with patch.object(api, "_request", side_effect=bad):
        await refresh(hass, entry)
    assert writes == []
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


async def test_service_failure_never_retries_before_readback(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    attempted = []

    async def fail(call):
        attempted.append(dict(call.data))
        raise HomeAssistantError("device offline")

    hass.services.async_register("climate", "set_temperature", fail)
    await refresh(hass, entry)
    await refresh(hass, entry)
    assert len(attempted) == 1
    assert writes == []
    assert entry.runtime_data.native.data["pending"] is not None


@pytest.mark.parametrize("race", ["manual", "unload", "competing_controller"])
async def test_inflight_backend_race_prevents_write(hass, plant, race):
    entry, writes, _ = plant
    seed(entry)
    entered, release = asyncio.Event(), asyncio.Event()
    original = api._request

    async def delayed(hass, url, path, payload=None, *, headers=None):
        result = await original(hass, url, path, payload)
        if path == "control":
            entered.set()
            await release.wait()
        return result

    with patch.object(api, "_request", side_effect=delayed):
        task = asyncio.create_task(entry.runtime_data.async_refresh())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if race == "manual":
                hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
            elif race == "unload":
                entry.runtime_data.native.running = False
            else:
                hass.states.async_set(
                    "sensor.competing", "active", {"managed_climates": {"x": CLIMATE}}
                )
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
        await hass.async_block_till_done()
    assert writes == []
    assert entry.runtime_data.native.data["pending"] is None


async def test_competing_controller_blocks_native(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    hass.states.async_set(
        "sensor.other_controller", "active", {"managed_climates": {"renamed": CLIMATE}}
    )
    await refresh(hass, entry)
    assert writes == []
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


@pytest.mark.parametrize(
    "mode",
    [
        "versuch",
        "aus",
        "schatten",
        "unknown",
        "unavailable",
        "wartung_unbekannt",
        "active",
        "wartung",
    ],
)
async def test_legacy_handoff_only_releases_confirmed_maintenance(hass, plant, mode):
    entry, writes, _ = plant
    hass.states.async_set("sensor.owner", mode, {"managed_heads": ["native_test"]})
    seed(entry)
    await refresh(hass, entry)
    assert bool(writes) is (mode == "wartung")


@pytest.mark.parametrize(
    "attributes",
    [
        {"managed_heads": ["renamed_key"]},
        {"managed_heads": "native_test"},
        {"managed_heads": [None]},
        {"managed_climates": None},
        {"managed_climates": {"x": None}},
    ],
)
async def test_ambiguous_controller_contract_blocks(hass, plant, attributes):
    entry, writes, _ = plant
    hass.states.async_set("sensor.owner", "aus", attributes)
    seed(entry)
    await refresh(hass, entry)
    assert writes == []


async def test_owner_appearing_while_backend_returns_hold_disconnects(hass, plant):
    entry, writes, _ = plant
    original = api._request

    async def hold(hass, url, path, payload=None, *, headers=None):
        if path == "control":
            hass.states.async_set(
                "sensor.owner", "active", {"managed_climates": {"x": CLIMATE}}
            )
            return {"request_id": payload["request_id"], "command": None}
        return await original(hass, url, path, payload)

    with patch.object(api, "_request", side_effect=hold):
        await refresh(hass, entry)
    assert writes == []
    assert not entry.runtime_data.native.online


@pytest.mark.parametrize(
    "stored",
    [{}, [], {"paused": {}, "observed": {}, "pending": None, "next_at": "bad"}],
)
async def test_corrupt_restore_is_not_treated_as_a_new_controller(hass, plant, stored):
    entry, writes, _ = plant
    from custom_components.climatiq.native import NativeControl

    controller = NativeControl(HomeAssistantHost(hass, entry), entry)
    with (
        patch.object(controller.store, "async_load", return_value=stored),
        patch.object(controller.store, "async_save") as save,
    ):
        with pytest.raises(HomeAssistantError):
            await controller.load()
        save.assert_not_awaited()
    assert not controller.running
    assert writes == []


@pytest.mark.parametrize("mode", ["active", "aus", "schatten", "wartung", "unknown"])
def test_public_conflict_query_preserves_exact_mapping_veto(hass, mode):
    from custom_components.climatiq.native import conflicting_controller

    hass.states.async_set(
        "sensor.owner", mode, {"managed_climates": {"alias": CLIMATE}}
    )
    assert (
        conflicting_controller(HomeAssistantHost(hass, None), [CLIMATE])
        == "sensor.owner"
    )
    assert (
        conflicting_controller(HomeAssistantHost(hass, None), ["climate.unrelated"])
        is None
    )
    assert conflicting_controller(HomeAssistantHost(hass, None), []) is None


def test_explicit_entity_mapping_takes_precedence_over_aliases(hass):
    from custom_components.climatiq.native import conflicting_controller

    hass.states.async_set(
        "sensor.owner",
        "versuch",
        {
            "managed_climates": {"native_test": "climate.unrelated"},
            "managed_heads": ["native_test"],
        },
    )
    assert conflicting_controller(HomeAssistantHost(hass, None), [CLIMATE]) is None
    assert (
        conflicting_controller(HomeAssistantHost(hass, None), ["climate.unrelated"])
        == "sensor.owner"
    )


@pytest.mark.parametrize(
    "attributes", [{}, {"restored": True}, {"assumed_state": True}]
)
def test_stale_or_restored_maintenance_cannot_release_legacy_owner(
    hass, freezer, attributes
):
    from custom_components.climatiq.native import conflicting_controller

    hass.states.async_set(
        "sensor.owner", "wartung", {"managed_heads": ["alias"], **attributes}
    )
    if not attributes:
        assert conflicting_controller(HomeAssistantHost(hass, None), [CLIMATE]) is None
        freezer.tick(timedelta(seconds=301))
    assert (
        conflicting_controller(HomeAssistantHost(hass, None), [CLIMATE])
        == "sensor.owner"
    )


def test_maintenance_release_does_not_hide_a_second_controller(hass):
    from custom_components.climatiq.native import conflicting_controller

    hass.states.async_set("sensor.legacy", "wartung", {"managed_heads": ["alias"]})
    hass.states.async_set(
        "sensor.owner", "active", {"managed_climates": {"alias": CLIMATE}}
    )
    assert (
        conflicting_controller(HomeAssistantHost(hass, None), [CLIMATE])
        == "sensor.owner"
    )


async def test_new_owner_while_waiting_for_cycle_lock_prevents_backend_call(
    hass, plant
):
    entry, writes, requests = plant
    controller = entry.runtime_data.native
    profile = {
        "mode": "heat",
        "min_c": 20,
        "max_c": 24,
        "setpoint_c": 22,
        "device_min_c": 16,
        "device_max_c": 30,
        "step_c": 0.5,
        "samples": [[120, 19], [0, 19]],
    }
    before = len(requests)
    await controller.lock.acquire()
    try:
        task = asyncio.create_task(
            controller.cycle([profile], None, controller.snapshot())
        )
        await asyncio.sleep(0)
        assert not task.done()
        hass.states.async_set(
            "sensor.owner", "active", {"managed_climates": {"x": CLIMATE}}
        )
    finally:
        controller.lock.release()
    await task
    assert writes == []
    assert len(requests) == before
    assert not controller.online


async def test_new_owner_after_persisted_intent_prevents_send(hass, plant):
    entry, writes, _ = plant
    controller = entry.runtime_data.native
    save = controller.store.async_save

    async def competing(data):
        await save(data)
        hass.states.async_set(
            "sensor.owner", "active", {"managed_climates": {"x": CLIMATE}}
        )

    seed(entry)
    with patch.object(controller.store, "async_save", side_effect=competing):
        await refresh(hass, entry)
    assert writes == []
    assert controller.data["pending"] is None
    assert not controller.online


async def test_pause_introduced_during_backend_call_is_respected(hass, plant):
    entry, writes, _ = plant
    controller = entry.runtime_data.native
    original = api._request

    async def pause(hass, url, path, payload=None, *, headers=None):
        result = await original(hass, url, path, payload)
        if path == "control":
            controller.data["paused"][CLIMATE] = (
                dt_util.utcnow() + timedelta(minutes=30)
            ).isoformat()
        return result

    seed(entry)
    with patch.object(api, "_request", side_effect=pause):
        await refresh(hass, entry)
    assert writes == []
    assert controller.data["pending"] is None
    assert controller.status(CLIMATE)[0] == "paused"


@pytest.mark.parametrize("failure", ["load", "verify", "save"])
async def test_storage_fault_prevents_later_retry_without_verified_restore(
    hass, plant, failure
):
    entry, writes, _ = plant
    controller = entry.runtime_data.native
    seed(entry)
    if failure == "save":
        faulty = patch.object(
            controller.store,
            "async_save",
            side_effect=HomeAssistantError("synthetic save failure"),
        )
    elif failure == "load":
        faulty = patch.object(
            controller.store,
            "async_load",
            side_effect=HomeAssistantError("synthetic load failure"),
        )
    else:
        faulty = patch.object(controller.store, "async_load", return_value=None)
    with faulty:
        await refresh(hass, entry)
    assert writes == []
    assert not controller.persistence_ok
    assert controller.status(CLIMATE)[0] == "disconnected"
    await refresh(hass, entry)
    assert writes == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("paused", {CLIMATE: "not a timestamp"}),
        ("paused", {CLIMATE: "2026-01-01T00:00:00"}),
        ("observed", {CLIMATE: ["heat", True, "low"]}),
        ("observed", {CLIMATE: ["heat", 10**400, "low"]}),
        ("readback", None),
        (
            "readback",
            {
                CLIMATE: {
                    "requested_c": 22.5,
                    "observed_c": None,
                    "result": "timeout",
                    "at": "not a timestamp",
                }
            },
        ),
        (
            "pending",
            {"entity": CLIMATE, "settings": ["heat", 22.5, "low"], "expires": "broken"},
        ),
    ],
)
async def test_invalid_safety_fields_fail_restore_closed(hass, plant, field, value):
    from custom_components.climatiq.native import NativeControl

    entry, writes, _ = plant
    data = {
        "paused": {},
        "observed": {},
        "pending": None,
        "next_at": None,
        field: value,
    }
    controller = NativeControl(HomeAssistantHost(hass, entry), entry)
    with patch.object(controller.store, "async_load", return_value=data):
        with pytest.raises(HomeAssistantError):
            await controller.load()
    assert not controller.persistence_ok
    assert writes == []


async def test_failed_pause_resume_keeps_pause_and_disconnects(hass, plant):
    entry, writes, _ = plant
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    controller = entry.runtime_data.native
    until = controller.status(CLIMATE)[1]
    assert until is not None
    with patch.object(
        controller.store,
        "async_save",
        side_effect=HomeAssistantError("synthetic save failure"),
    ):
        with pytest.raises(HomeAssistantError):
            await controller.resume(CLIMATE, until)
    assert controller.data["paused"][CLIMATE] == until
    assert not controller.persistence_ok
    assert controller.status(CLIMATE)[0] == "disconnected"
    assert writes == []


async def test_valid_same_value_device_readback_is_not_lost(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    await refresh(hass, entry)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    controller = entry.runtime_data.native
    assert controller.data["readback"][CLIMATE]["result"] == "confirmed"
    assert controller.data["pending"] is None
    assert controller.persistence_ok
    assert len(writes) == 1


@pytest.mark.parametrize("value", ["unknown", "unavailable", "nan", "inf"])
def test_freshness_requires_a_numeric_external_room_reading(hass, value):
    from custom_components.climatiq.native import fresh_temperature

    hass.states.async_set(ROOM, value, {"unit_of_measurement": "°C"})
    assert not fresh_temperature(HomeAssistantHost(hass, None), {"temperature": ROOM})


async def test_concurrent_refresh_does_not_double_write(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    await asyncio.gather(*(entry.runtime_data.async_refresh() for _ in range(3)))
    await hass.async_block_till_done()
    assert len(writes) == 1


async def test_failed_persistence_prevents_device_write(hass, plant):
    entry, writes, _ = plant
    await refresh(hass, entry)
    seed(entry)
    controller = entry.runtime_data.native
    with patch.object(
        controller.store, "async_save", side_effect=HomeAssistantError("disk full")
    ):
        await refresh(hass, entry)
    assert writes == []


async def test_control_backend_failure_disconnects(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    original = api._request

    async def fail_control(hass, url, path, payload=None, *, headers=None):
        if path == "control":
            raise api.BackendError
        return await original(hass, url, path, payload)

    with patch.object(api, "_request", side_effect=fail_control):
        await refresh(hass, entry)
    assert writes == []
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


@pytest.mark.parametrize(
    "mode,changes",
    [
        ("off", {}),
        ("cool", {}),
        ("unavailable", {}),
        ("heat", {"supported_features": 0}),
        ("heat", {"target_temp_step": 0.1}),
        ("heat", {"temperature": None}),
    ],
)
async def test_ineligible_device_never_writes(hass, plant, mode, changes):
    entry, writes, _ = plant
    hass.states.async_set(CLIMATE, mode, {**ATTRS, **changes})
    await hass.async_block_till_done()
    seed(entry)
    await refresh(hass, entry)
    assert writes == []


@pytest.mark.parametrize("target", [22.5, None])
async def test_late_or_unavailable_readback_keeps_pause(hass, plant, target):
    entry, writes, _ = plant
    seed(entry)
    await refresh(hass, entry)
    controller = entry.runtime_data.native
    controller.data["pending"]["expires"] = (
        dt_util.utcnow() - timedelta(seconds=1)
    ).isoformat()
    hass.states.async_set(
        CLIMATE, "heat" if target else "unavailable", {**ATTRS, "temperature": target}
    )
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert controller.data["pending"] is None
    assert CLIMATE in controller.data["paused"]
    assert len(writes) == 1


async def test_legacy_executor_before_entity_mapping(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    hass.states.async_set(
        "sensor.old_controller", "versuch", {"managed_heads": ["native_test"]}
    )
    await refresh(hass, entry)
    assert writes == []
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


async def test_retired_status_option_keeps_safety_veto_even_with_native_enabled(
    hass, plant
):
    entry, writes, _ = plant
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "controller_status": "sensor.retired"}
    )
    seed(entry)
    await refresh(hass, entry)
    assert entry.runtime_data.native is not None
    assert writes == []
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


async def test_mismatched_response_id_never_accepted(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    original = api._request

    async def stale(hass, url, path, payload=None, *, headers=None):
        data = await original(hass, url, path, payload)
        if path == "control":
            data["request_id"] = "0" * 32
        return data

    with patch.object(api, "_request", side_effect=stale):
        await refresh(hass, entry)
    assert writes == []
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


async def test_unexpected_rounding_is_visible_without_changing_resolution(hass, plant):
    entry, writes, _ = plant
    seed(entry)
    await refresh(hass, entry)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    controller = entry.runtime_data.native
    result = (await controller.store.async_load())["readback"][CLIMATE]
    assert (result["requested_c"], result["observed_c"], result["result"]) == (
        22.5,
        23,
        "changed",
    )
    assert controller.status(CLIMATE)[0] == "paused"
    sensor = next(iter(hass.data["climatiq"]))
    attrs = hass.states.get(sensor.entity_id).attributes
    assert attrs["last_readback"] == result
    assert attrs["control_step_c"] == 0.5
    assert len(writes) == 1


@pytest.mark.parametrize(
    "plant", [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2}], indirect=True
)
async def test_ac22_only_one_native_step_before_confirmed_response(
    hass, plant, freezer
):
    entry, writes, requests = plant
    for _ in range(10):
        freezer.tick(timedelta(minutes=2))
        hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        if writes:
            break
    assert writes == [{"entity_id": CLIMATE, "temperature": 23.5}]
    assert "setpoint_margin_c" not in requests[-1]["units"][0]
    await refresh(hass, entry)
    assert requests[-1]["units"][0]["blocked"]
    assert "setpoint_margin_c" not in requests[-1]["units"][0]
    # A rounded readback is a failed response. No retry with a bigger step.
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 24})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert entry.runtime_data.native.status(CLIMATE)[0] == "paused"
    assert len(writes) == 1


@pytest.mark.parametrize("direction", [1, -1])
def test_ac22_relay_double_checks_extra_step(direction):
    from custom_components.climatiq.native import _safe_step

    current = 23 if direction == 1 else 21
    measured = 21 if direction == 1 else 23
    samples = [[800, measured], [507, measured], [214, measured]]
    unit = {
        "min_c": 21.5,
        "max_c": 22.5,
        "setpoint_c": current,
        "mode": "heat",
        "device_min_c": 16,
        "device_max_c": 30,
        "step_c": 0.5,
        "setpoint_margin_c": 1,
        "samples": samples,
        "blocked": False,
    }
    command = {"from_c": current, "to_c": current + direction * 0.5}
    assert _safe_step(unit, command)
    for changes in (
        {"blocked": True},
        {"mode": "off"},
        {"samples": samples[-1:]},
        {"samples": [samples[0], [507, 22], samples[-1]]},
    ):
        assert not _safe_step({**unit, **changes}, command)


@pytest.mark.parametrize(
    "plant", [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2}], indirect=True
)
async def test_silent_temperature_still_allows_one_step(hass, plant, freezer):
    entry, writes, requests = plant
    hass.states.async_set(ROOM, "21.3", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    for minute in range(2, 31, 2):
        freezer.tick(timedelta(minutes=2))
        await refresh(hass, entry)
        if writes and entry.runtime_data.native.data["pending"]:
            assert requests[-1]["units"][0]["last_known"]
            assert minute == 6
            assert writes == [{"entity_id": CLIMATE, "temperature": 23.5}]
            hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23.5})
            await hass.async_block_till_done()
    assert len(writes) == 1
    assert entry.runtime_data.native.status(CLIMATE)[0] == "active"


async def test_last_known_expires_during_intent_save(hass, plant, freezer):
    entry, writes, requests = plant
    hass.states.async_set(ROOM, "18.5", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    native = entry.runtime_data.native
    save = native._save
    attempted = []

    async def delayed():
        if native.data.get("pending"):
            attempted.append(True)
            freezer.tick(timedelta(seconds=2))
        await save()

    freezer.tick(timedelta(seconds=1799))
    with patch.object(native, "_save", delayed):
        await refresh(hass, entry)
    assert attempted and not writes
    assert native.data.get("pending") is None


@pytest.mark.parametrize("index", [0, 1])
async def test_older_planner_only_gets_fresh_peers_after_rejection(hass, index):
    payload = {
        "request_id": "f" * 32,
        "full_range": True,
        "units": [
            {"last_known": True, "head_c": 22, "blocked": False},
            {"blocked": False},
        ],
    }
    command = {"index": index, "from_c": 22, "to_c": 22.5}
    response = {"request_id": payload["request_id"], "command": command}
    with patch.object(
        api,
        "_request",
        side_effect=[
            {"service": "climatiq", "api": 1, "full_range": True},
            api._UnsupportedRequest(),
            response,
        ],
    ) as request:
        if index:
            assert (
                await api.control(hass, "http://backend", payload, mode="native")
                == command
            )
        else:
            with pytest.raises(api.BackendError):
                await api.control(hass, "http://backend", payload, mode="native")
    assert "full_range" not in request.call_args.args[3]
    assert request.call_args.args[3]["units"] == [{"blocked": True}, {"blocked": False}]
    assert payload["units"][0]["last_known"]


@pytest.mark.parametrize("event", ["readback", "fan_readback", "manual"])
async def test_last_known_consumed_across_heads_sharing_room_sensor(
    hass, plant, freezer, event
):
    entry, _, _ = plant
    native = entry.runtime_data.native
    peer = "climate.peer"
    other = {"temperature": ROOM, "climate": peer}
    freezer.tick(timedelta(seconds=301))
    now = dt_util.utcnow()
    if event == "manual":
        native.manual_since[peer] = now
    else:
        native.data.setdefault(event, {})[peer] = {"at": now.isoformat()}
    with patch.object(native, "units", [*native.units, other]):
        assert not native._unused_report(0)
        other["temperature"] = "sensor.other"
        assert native._unused_report(0)
        other["temperature"] = ROOM
        freezer.tick(timedelta(seconds=1))
        hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
        assert native._unused_report(0)
    native.data.get(event, {}).pop(peer, None)


async def test_direct_cold_vote_raises_only_once_inside_band(hass, plant, freezer):
    entry, writes, requests = plant
    hass.states.async_set(ROOM, "21.95", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    sensor = next(s for s in hass.data["climatiq"] if s.climate == CLIMATE)
    payload = {
        "entity_id": sensor.entity_id,
        "confirmed": True,
        "feedback": "too_cold",
        "request_heat": True,
    }
    await hass.services.async_call("climatiq", "feedback", payload, blocking=True)
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
    assert "heat_request" not in sensor.extra_state_attributes
    assert "feedback" not in str(requests[-1])
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    await hass.services.async_call("climatiq", "feedback", payload, blocking=True)
    freezer.tick(timedelta(minutes=16))
    hass.states.async_set(ROOM, "21.95", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    assert len(writes) == 1


@pytest.mark.parametrize(
    "kind,room,limits,target",
    [
        ("too_cold", 20.4, (20.5, 24.5), 22.5),
        ("too_warm", 23.6, (19.5, 23.5), 21.5),
        ("comfortable", 20.4, (20, 24), None),
    ],
)
async def test_learned_limits_drive_real_planner_without_changing_configuration(
    hass, plant, freezer, kind, room, limits, target
):
    from custom_components.climatiq.actions import history

    entry, writes, requests = plant
    # Preferences apply per three local hours. Stay clear of the boundary.
    now = dt_util.now()
    if (now + timedelta(minutes=5)).hour // 3 != now.hour // 3:
        freezer.tick(timedelta(minutes=5))
        now = dt_util.now()
    records = [
        {
            "id": str(day),
            "climate": CLIMATE,
            "confirmed": True,
            "feedback": kind,
            "room_c": room,
            "min_c": 20,
            "max_c": 24,
            "at": (now - timedelta(days=day)).isoformat(),
        }
        for day in (1, 2, 3, 4)
    ]
    await history(hass, entry.entry_id).async_save(records)
    hass.states.async_set(ROOM, str(room), {"unit_of_measurement": "°C"})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=90))
    hass.states.async_set(ROOM, str(room), {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    profile = requests[-1]["units"][0]
    assert (profile["min_c"], profile["max_c"]) == limits
    sensor = next(s for s in hass.data["climatiq"] if s.climate == CLIMATE)
    attrs = sensor.extra_state_attributes
    assert (attrs["min_c"], attrs["max_c"]) == limits
    assert (sensor.unit["min_c"], sensor.unit["max_c"]) == (20, 24)
    assert attrs["comfort_learning"]["mode"] == "active"
    assert writes == (
        [] if target is None else [{"entity_id": CLIMATE, "temperature": target}]
    )
    await hass.services.async_call(
        "climatiq", "reset_comfort", {"entity_id": sensor.entity_id}, blocking=True
    )
    await refresh(hass, entry)
    profile = requests[-1]["units"][0]
    assert (profile["min_c"], profile["max_c"]) == (20, 24)


@pytest.mark.parametrize("new_report_at", ["never", "before_ack", "after_ack"])
async def test_report_between_write_and_readback(hass, plant, freezer, new_report_at):
    entry, writes, requests = plant
    seed(entry)
    await refresh(hass, entry)
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
    freezer.tick(timedelta(seconds=10))
    if new_report_at == "before_ack":
        hass.states.async_set(ROOM, "18.5", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
    freezer.tick(timedelta(seconds=10))
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=10))
    if new_report_at == "after_ack":
        hass.states.async_set(ROOM, "18.5", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
    for seconds in (270, 1, 299, 300):
        freezer.tick(timedelta(seconds=seconds))
        await refresh(hass, entry)
    assert requests[-1]["units"][0]["last_known"] is True
    assert writes[1:] == (
        [{"entity_id": CLIMATE, "temperature": 23.0}]
        if new_report_at != "never"
        else []
    )


@pytest.mark.parametrize(
    ("result", "offset", "available"),
    [
        ("confirmed", -10, True),
        ("confirmed", 0, False),
        ("confirmed", None, False),
        ("confirmed", 30, False),
        ("timeout", -10, False),
        ("changed", -10, False),
    ],
)
async def test_shared_sensor_readback_boundary(
    hass, plant, freezer, result, offset, available
):
    entry, _, _ = plant
    native = entry.runtime_data.native
    peer = "climate.peer"
    report = hass.states.get(ROOM).last_reported
    freezer.tick(timedelta(seconds=20))
    record = {"at": dt_util.utcnow().isoformat(), "result": result}
    if offset is not None:
        record["room_report_at"] = (report + timedelta(seconds=offset)).isoformat()
    other = {"temperature": ROOM, "climate": peer}
    with (
        patch.object(native, "units", [*native.units, other]),
        patch.dict(native.data, {"readback": {peer: record}}),
    ):
        assert native._unused_report(0) is available


@pytest.mark.parametrize("flag", ["restored", "assumed_state"])
async def test_unverified_climate_state_cannot_authorize_increase(hass, plant, flag):
    entry, writes, requests = plant
    seed(entry)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, flag: True})
    await hass.async_block_till_done()
    sensor = next(
        sensor for sensor in hass.data["climatiq"] if sensor.climate == CLIMATE
    )
    assert (
        hass.states.get(sensor.entity_id).attributes["automation_reason"]
        == "unverified_device"
    )
    await refresh(hass, entry)
    assert writes == []
    assert requests[-1]["units"][0]["blocked"]
    assert entry.runtime_data.data[0]["automation_state"] == "blocked"
    assert entry.runtime_data.data[0]["automation_reason"] == "unverified_device"
    attrs = hass.states.get(sensor.entity_id).attributes
    assert attrs["automation_state"] == "blocked"
    assert attrs["automation_reason"] == "unverified_device"
    hass.states.async_set(CLIMATE, "heat", ATTRS)
    await hass.async_block_till_done()
    assert "automation_reason" not in hass.states.get(sensor.entity_id).attributes


@pytest.mark.parametrize("flag", ["restored", "assumed_state"])
async def test_unverified_echo_waits_for_real_readback(hass, plant, flag, freezer):
    entry, writes, _ = plant
    seed(entry)
    await refresh(hass, entry)
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
    controller = entry.runtime_data.native
    attrs = {**ATTRS, "temperature": 22.5}
    hass.states.async_set(CLIMATE, "heat", {**attrs, flag: True})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert controller.data["pending"] is not None

    freezer.tick(timedelta(seconds=31))
    hass.states.async_set(CLIMATE, "heat", attrs)
    await hass.async_block_till_done()
    assert controller.data["pending"] is None
    assert controller.data["readback"][CLIMATE]["result"] == "confirmed"
    assert CLIMATE not in controller.data["paused"]
    assert len(writes) == 1


@pytest.mark.parametrize(
    "plant,room,limit",
    [
        ({"min_c": 23, "max_c": 24}, 24.6, 18),
        ({"min_c": 21.5, "max_c": 23}, 20.9, 30),
        (
            {
                "min_c": 23,
                "max_c": 24,
                "setpoint_margin_c": 0.5,
                "setpoint_reduction_c": 1,
            },
            24.6,
            18,
        ),
    ],
    indirect=["plant"],
)
async def test_full_range(hass, plant, freezer, room, limit):
    entry, writes, requests = plant
    direction = 1 if limit == 30 else -1
    current = 23

    def report(value):
        hass.states.async_set(ROOM, str(value), {"unit_of_measurement": "°C"})

    report(room)
    await refresh(hass, entry)
    for count in range(15):
        freezer.tick(timedelta(minutes=14))
        report(room)
        await refresh(hass, entry)
        assert len(writes) == count
        freezer.tick(timedelta(minutes=1))
        report(room)
        await refresh(hass, entry)
        if current == limit:
            assert len(writes) == count
            break
        current += direction * 0.5
        assert writes[-1]["temperature"] == current
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": current})
        await hass.async_block_till_done()
    assert current == limit
    assert requests[-1]["full_range"] is True
    assert requests[-1]["units"][0]["head_c"] == 19
    if limit == 18:
        for value in (23.4, 23.2):
            freezer.tick(timedelta(minutes=2))
            report(value)
            await refresh(hass, entry)
        assert writes[-1]["temperature"] == 18.5


async def test_sensor_silence_repairs(hass, plant, freezer):
    from homeassistant.helpers import issue_registry as ir

    entry, writes, _ = plant

    def issues():
        return [
            i
            for i in ir.async_get(hass).issues.values()
            if i.translation_key == "room_sensor_not_reporting"
        ]

    hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    freezer.tick(timedelta(minutes=29))
    await refresh(hass, entry)
    assert not issues()
    freezer.tick(timedelta(minutes=1))
    await refresh(hass, entry)
    assert len(issues()) == 1
    hass.states.async_set(ROOM, "unavailable")
    await refresh(hass, entry)
    assert len(issues()) == 1
    hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    assert not issues()
    assert not writes


def test_relay_rejects_satisfied_head_and_in_band_reduction():
    from custom_components.climatiq.native import _safe_step

    profile = dict(
        mode="heat",
        blocked=False,
        min_c=21.5,
        max_c=23,
        device_min_c=16,
        device_max_c=30,
        step_c=0.5,
        setpoint_c=21.5,
        samples=[[90, 23.6], [0, 23.6]],
    )
    down = dict(from_c=21.5, to_c=21)
    assert _safe_step(profile, down)
    assert not _safe_step(dict(profile, head_c=22.5), down)
    assert not _safe_step(
        dict(profile, setpoint_c=24, samples=[[90, 22.5], [0, 22.8]]),
        dict(from_c=24, to_c=23.5),
    )


@pytest.mark.parametrize("advertised", [True, False])
async def test_control_negotiates_full_range(hass, advertised, freezer):
    health = {"service": "climatiq", "api": 1}
    if advertised:
        health["full_range"] = True
    payload = {
        "request_id": "a" * 32,
        "outdoor_c": 0,
        "full_range": True,
        "units": [
            dict(
                blocked=False,
                mode="heat",
                min_c=21.5,
                max_c=23,
                device_min_c=16,
                device_max_c=30,
                setpoint_c=21.5,
                step_c=0.5,
                samples=[[90, 23.6], [0, 23.6]],
                head_c=21,
            )
        ],
    }
    paths = []

    async def backend(hass, url, path, data=None, *, headers=None):
        paths.append(path)
        if path == "health":
            return health
        assert ("full_range" in data) is advertised
        assert ("head_c" in data["units"][0]) is advertised
        return control(data)

    with patch.object(api, "_request", side_effect=backend):
        for mode in ("native", "shadow"):
            result = await api.control(hass, "http://backend", payload, mode=mode)
            assert result == (
                {"index": 0, "from_c": 21.5, "to_c": 21} if advertised else None
            )
        assert paths == ["health", "control", "control"]
        freezer.tick(timedelta(minutes=5))
        advertised = not advertised
        health["full_range"] = advertised
        await api.control(hass, "http://backend", payload, mode="native")
        assert paths[3:] == ["health", "control"]
    assert payload["full_range"] and payload["units"][0]["head_c"] == 21
