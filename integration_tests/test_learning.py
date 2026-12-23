"""Cross-check history loading and rollback against the HA device adapter."""

from datetime import timedelta
import json
from unittest.mock import patch

import pytest
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from scripts.prepare_history import prepare
from custom_components.climatiq.learning import Learning
from custom_components.climatiq.thermal import ThermalModel
from custom_components.climatiq.thermal_store import store
from integration_tests.test_native import ATTRS, CLIMATE, ROOM, plant as plant, refresh


def observations(now):
    return {
        CLIMATE: [
            [
                now - 300 * i,
                21 + (i % 6) / 10,
                {"mode": "heat", "setpoint_c": 23, "outdoor_c": 3},
            ]
            for i in range(240, 0, -1)
        ]
    }


async def test_real_store_roundtrip_and_mapping(hass, plant, tmp_path):
    entry, writes, _ = plant
    now = dt_util.utcnow().timestamp()
    model = Learning(hass, entry, {CLIMATE: ThermalModel()})
    src = prepare(
        {"entry_id": entry.entry_id, "data": entry.data}, observations(now), now
    )
    model.seed = tmp_path / "history.json"
    await model.storage.async_remove()
    await hass.async_add_executor_job(model.seed.write_text, json.dumps(src))
    await model.load()
    assert model.sources[CLIMATE] == "imported"
    assert model.imported[CLIMATE] == 240
    assert len(model.models[CLIMATE].models[30][0].rows) == 234
    assert not model.models[CLIMATE].pending[30]
    restored = Learning(hass, entry, {CLIMATE: ThermalModel()})
    await restored.load()
    assert restored.sources[CLIMATE] == "restored"
    assert (
        restored.models[CLIMATE].validation[30] == model.models[CLIMATE].validation[30]
    )
    bad = await model.storage.async_load()
    bad["rooms"][CLIMATE]["fingerprint"] = "changed"
    await model.storage.async_save(bad)
    changed = Learning(hass, entry, {CLIMATE: ThermalModel()})
    await changed.load()
    assert not changed.sources and not changed.models[CLIMATE].models[30][0].rows
    assert writes == []


async def test_wrong_seed_never_installed(hass, plant, tmp_path):
    entry, writes, _ = plant
    model = Learning(hass, entry, {CLIMATE: ThermalModel()})
    await model.storage.async_remove()
    model.seed = tmp_path / "wrong.json"
    await hass.async_add_executor_job(
        model.seed.write_text, '{"schema":1,"entry_id":"another"}'
    )
    await model.load()
    assert not model.writable and not model.sources
    await model.save(force=True)
    assert await model.storage.async_load() is None
    assert not writes


@pytest.mark.parametrize(
    "plant", [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2}], indirect=True
)
@pytest.mark.parametrize(
    "action", ["expire", "manual", "recovered", "lost_gate", "frozen", "unavailable"]
)
async def test_confirmed_boost_only_unwinds_on_failure(hass, plant, freezer, action):
    entry, writes, requests = plant
    for _ in range(10):
        freezer.tick(timedelta(minutes=2))
        hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        if writes:
            break
    assert writes == [{"entity_id": CLIMATE, "temperature": 23.5}]
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23.5})
    await hass.async_block_till_done()
    controller = entry.runtime_data.native
    assert CLIMATE in controller.boosts
    if action == "unavailable":
        hass.states.async_set(CLIMATE, "unavailable")
        await hass.async_block_till_done()
        assert CLIMATE not in controller.boosts
    if action == "manual":
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 24})
        await hass.async_block_till_done()
        assert CLIMATE not in controller.boosts
    freezer.tick(timedelta(minutes=10))
    if action == "frozen":
        entry.runtime_data.suspect.add(CLIMATE)
        entry.runtime_data.frozen_at[CLIMATE] = dt_util.utcnow()
    else:
        hass.states.async_set(ROOM, "unavailable", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    assert len(writes) == 1
    freezer.tick(timedelta(minutes=6))
    if action == "recovered":
        hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    if action == "lost_gate":
        with patch.object(controller, "_compatible", return_value=False):
            await refresh(hass, entry)
    else:
        await refresh(hass, entry)
    if action in ("expire", "frozen"):
        assert writes[-1] == {"entity_id": CLIMATE, "temperature": 23}
        assert requests[-1]["units"][0]["rollback_c"] == 23
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=20))
        await refresh(hass, entry)
        assert len(writes) == 2
    else:
        assert len(writes) == 1


async def test_learning_breaks_windows_on_conflicts(hass, plant):
    entry, _, _ = plant
    learner = Learning(hass, entry, {CLIMATE: ThermalModel()})
    at = dt_util.utcnow().timestamp()
    for i, flags in enumerate(
        (
            {},
            {"room_reported_at": at},
            {"excluded": True},
            {"defrost": True},
            {"hvac_action": "idle"},
            {"paused": True},
        )
    ):
        learner.record(
            CLIMATE,
            at + i * 300,
            22,
            {"mode": "heat", "setpoint_c": 23, "step_c": 1, **flags},
        )
    assert [row[2] for row in learner.rows[CLIMATE]] == ["heat"] + [None] * 5
    assert learner.steps[CLIMATE] == 1
    learner.writable = True
    with patch.object(learner.storage, "async_save", side_effect=OSError):
        await learner.save(force=True)
    assert learner.diagnostics(CLIMATE, None)["thermal_storage"] == "unavailable"


async def test_silent_channel_last_known_without_inventing_reports(
    hass, plant, freezer
):
    entry, writes, requests = plant
    hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    original = hass.states.get(ROOM)
    coordinator = entry.runtime_data
    samples = list(coordinator.samples[CLIMATE])
    for seconds in (301, 479, 120, 1, 299, 599, 1):
        freezer.tick(timedelta(seconds=seconds))
        await refresh(hass, entry)
        quality = coordinator.room_quality[CLIMATE]
        assert quality["status"] == "last_known" and quality["weight"] == 0
        assert coordinator.native.status(CLIMATE) == ("active", None)
        sensor = next(
            sensor
            for sensor in hass.data["climatiq"]
            if sensor.coordinator.config_entry is entry
        )
        attrs = hass.states.get(sensor.entity_id).attributes
        assert attrs["automation_state"] == "active"
        assert attrs["room_sensor_quality"]["status"] == "last_known"
        assert attrs["room_sensor_quality"]["weight"] == 0
        assert hass.states.get(ROOM) is original
        assert list(coordinator.samples[CLIMATE]) == samples
        assert requests[-1]["units"][0]["last_known"] is True
        assert not writes
    freezer.tick(timedelta(seconds=1))
    await refresh(hass, entry)
    assert coordinator.room_quality[CLIMATE]["status"] == "stale"
    assert coordinator.native.status(CLIMATE) == ("blocked", None)
    hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    assert coordinator.native.status(CLIMATE) == ("active", None)
    assert not writes


async def confirm_boost(hass, plant, freezer):
    entry, writes, _ = plant
    for _ in range(10):
        freezer.tick(timedelta(minutes=2))
        hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        if writes:
            break
    assert writes[-1]["temperature"] == 23.5
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23.5})
    await hass.async_block_till_done()
    assert CLIMATE in entry.runtime_data.native.boosts


@pytest.mark.parametrize(
    "plant", [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2}], indirect=True
)
async def test_grace_defers_failure_rollback_only_until_30_minutes(
    hass, plant, freezer
):
    entry, writes, requests = plant
    await confirm_boost(hass, plant, freezer)
    for _ in range(10):
        freezer.tick(timedelta(minutes=3))
        await refresh(hass, entry)
    assert len(writes) == 1 and entry.runtime_data.native.status(CLIMATE) == (
        "active",
        None,
    )
    freezer.tick(timedelta(seconds=1))
    await refresh(hass, entry)
    assert writes[-1]["temperature"] == 23
    assert requests[-1]["units"][0]["rollback_c"] == 23


HUMIDITY = "sensor.native_humidity"
HUMIDITY_ATTRS = {"device_class": "humidity", "unit_of_measurement": "%"}


def sibling_device(hass, entry, name):
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("synthetic", name)},
        name="Synthetic temperature/humidity device",
    )


def register_sibling_channels(hass, entry, *, same_device=True):
    """Use physical HA registry links, rather than a future helper's internals."""
    temperature_device = sibling_device(hass, entry, "ac23_temperature")
    humidity_device = (
        temperature_device
        if same_device
        else sibling_device(hass, entry, "ac23_unrelated_humidity")
    )
    registry = er.async_get(hass)
    for entity, device, kind in (
        (ROOM, temperature_device, "temperature"),
        (HUMIDITY, humidity_device, "humidity"),
    ):
        if registry.async_get(entity) is not None:
            registry.async_update_entity(entity, device_id=device.id)
            continue
        # HA reserves IDs of state-only entities too. These channels are set
        # afresh below, after their physical registry entries have been created.
        hass.states.async_remove(entity)
        registered = registry.async_get_or_create(
            "sensor",
            "synthetic",
            f"ac23_{kind}",
            suggested_object_id=entity.split(".", 1)[1],
            config_entry=entry,
            device_id=device.id,
            original_device_class=kind,
        )
        assert registered.entity_id == entity
    assert registry.async_get(ROOM).device_id == temperature_device.id
    assert registry.async_get(HUMIDITY).device_id == humidity_device.id
    return temperature_device


async def start_silent_sibling(hass, plant, *, same_device=True, humidity=True):
    entry, _, _ = plant
    register_sibling_channels(hass, entry, same_device=same_device)
    if humidity:
        hass.states.async_set(HUMIDITY, "40", HUMIDITY_ATTRS)
    hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    coordinator = entry.runtime_data
    return hass.states.get(ROOM), tuple(coordinator.samples[CLIMATE])


async def humidity_report(hass, plant, freezer, value, *, seconds=300):
    freezer.tick(timedelta(seconds=seconds))
    hass.states.async_set(HUMIDITY, str(value), HUMIDITY_ATTRS)
    await refresh(hass, plant[0])


@pytest.mark.parametrize(
    "plant",
    [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2, "humidity": HUMIDITY}],
    indirect=True,
)
@pytest.mark.parametrize("flag", [None, "restored", "assumed_state"])
async def test_boost_rollback_after_sibling_hold(hass, plant, freezer, flag):
    entry, writes, requests = plant
    await start_silent_sibling(hass, plant)
    await confirm_boost(hass, plant, freezer)
    for index in range(1, 10):
        await humidity_report(hass, plant, freezer, 40 + index)
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "holding"
    assert len(writes) == 1

    # An unverified echo of our target cannot establish continued ownership.
    if flag:
        hass.states.async_set(
            CLIMATE, "heat", {**ATTRS, "temperature": 23.5, flag: True}
        )
        await hass.async_block_till_done()
    await humidity_report(hass, plant, freezer, 50, seconds=1)
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "stale"
    unit = requests[-1]["units"][0]
    if flag:
        assert "rollback_c" not in unit
        assert len(writes) == 1
    else:
        assert unit["rollback_c"] == 23
        assert writes[1:] == [{"entity_id": CLIMATE, "temperature": 23}]


@pytest.mark.parametrize(
    "plant", [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2}], indirect=True
)
@pytest.mark.parametrize("target", [23.5, 24])
async def test_live_target_cannot_restore_lost_boost_ownership(
    hass, plant, freezer, target
):
    entry, writes, _ = plant
    await confirm_boost(hass, plant, freezer)
    controller = entry.runtime_data.native
    hass.states.async_set(
        CLIMATE, "heat", {**ATTRS, "temperature": 23.5, "restored": True}
    )
    await hass.async_block_till_done()
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": target})
    await hass.async_block_till_done()
    assert CLIMATE not in controller.boosts
    assert (CLIMATE in controller.data["paused"]) == (target != 23.5)
    assert len(writes) == 1


def assert_no_sibling_temperature_or_command(hass, plant, original, samples):
    entry, writes, requests = plant
    current = hass.states.get(ROOM)
    assert current is original
    assert current.last_reported == original.last_reported
    # Pruning is allowed. Re-timestamping, duplicating or adding samples is not.
    remaining = list(entry.runtime_data.samples[CLIMATE])
    assert all(sample in samples for sample in remaining)
    assert len(remaining) <= len(samples)
    assert all(at <= original.last_reported for at, _ in remaining)
    assert requests[-1]["units"][0]["blocked"]
    assert writes == []


@pytest.mark.parametrize("plant", [{"humidity": HUMIDITY}], indirect=True)
async def test_silent_channel_same_device_activity_holds_only_through_45_minutes(
    hass, plant, freezer
):
    entry, _, _ = plant
    original, samples = await start_silent_sibling(hass, plant)
    for index in range(1, 10):
        await humidity_report(hass, plant, freezer, 40 + index)
        if index >= 7:  # 35 through 45 min, beyond the ordinary 30-min grace.
            quality = entry.runtime_data.room_quality[CLIMATE]
            assert quality["status"] == "holding"
            assert quality["reason"] == "sibling_activity"
            assert quality["hold_until_age_s"] == 2700
            assert quality["weight"] == 0
            assert entry.runtime_data.native.status(CLIMATE) == ("holding", None)
            assert_no_sibling_temperature_or_command(hass, plant, original, samples)
    assert (dt_util.utcnow() - original.last_reported).total_seconds() == 2700
    # Fresh humidity cannot slide the deadline relative to the temperature report.
    await humidity_report(hass, plant, freezer, 50, seconds=1)
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "stale"
    assert entry.runtime_data.native.status(CLIMATE) == ("blocked", None)
    assert_no_sibling_temperature_or_command(hass, plant, original, samples)


@pytest.mark.parametrize("plant", [{"humidity": HUMIDITY}], indirect=True)
async def test_silent_channel_different_device_humidity_cannot_extend_grace(
    hass, plant, freezer
):
    original, samples = await start_silent_sibling(hass, plant, same_device=False)
    for index in range(1, 8):
        await humidity_report(hass, plant, freezer, 40 + index)
    entry = plant[0]
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "stale"
    assert entry.runtime_data.native.status(CLIMATE) == ("blocked", None)
    assert_no_sibling_temperature_or_command(hass, plant, original, samples)


@pytest.mark.parametrize("plant", [{"humidity": HUMIDITY}], indirect=True)
async def test_silent_channel_one_humidity_report_or_repoll_is_not_two_reports(
    hass, plant, freezer
):
    original, samples = await start_silent_sibling(hass, plant, humidity=False)
    await humidity_report(hass, plant, freezer, 41, seconds=1801)
    await refresh(hass, plant[0])
    assert plant[0].runtime_data.room_quality[CLIMATE]["status"] == "stale"
    assert_no_sibling_temperature_or_command(hass, plant, original, samples)


@pytest.mark.parametrize("plant", [{"humidity": HUMIDITY}], indirect=True)
@pytest.mark.parametrize(
    "failure", ["unavailable", "unknown", "removed", "invalid_unit"]
)
async def test_silent_channel_explicit_humidity_failure_revokes_extended_hold(
    hass, plant, freezer, failure
):
    original, samples = await start_silent_sibling(hass, plant)
    for index in range(1, 8):
        await humidity_report(hass, plant, freezer, 40 + index)
    entry = plant[0]
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "holding"
    if failure == "removed":
        hass.states.async_remove(HUMIDITY)
    elif failure == "invalid_unit":
        hass.states.async_set(
            HUMIDITY, "45", {"device_class": "humidity", "unit_of_measurement": "°C"}
        )
    else:
        hass.states.async_set(HUMIDITY, failure, HUMIDITY_ATTRS)
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "stale"
    assert entry.runtime_data.native.status(CLIMATE) == ("blocked", None)
    assert_no_sibling_temperature_or_command(hass, plant, original, samples)


@pytest.mark.parametrize("plant", [{"humidity": HUMIDITY}], indirect=True)
@pytest.mark.parametrize(
    "move_temperature", [False, True], ids=["humidity-moved", "device-replaced"]
)
async def test_silent_channel_device_change_invalidates_old_sibling_evidence(
    hass, plant, freezer, move_temperature
):
    original, samples = await start_silent_sibling(hass, plant)
    for index in range(1, 8):
        await humidity_report(hass, plant, freezer, 40 + index)
    entry = plant[0]
    assert entry.runtime_data.room_quality[CLIMATE]["reason"] == "sibling_activity"
    replacement = sibling_device(hass, entry, "ac23_replacement")
    registry = er.async_get(hass)
    registry.async_update_entity(HUMIDITY, device_id=replacement.id)
    if move_temperature:
        registry.async_update_entity(ROOM, device_id=replacement.id)
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "stale"
    assert_no_sibling_temperature_or_command(hass, plant, original, samples)


@pytest.mark.parametrize("plant", [{"humidity": "sensor.room_humidity"}], indirect=True)
@pytest.mark.parametrize("rise", [0, 2])
async def test_heating_response_veto_lasts_until_new_temperature(
    hass, plant, freezer, rise
):
    entry, writes, _ = plant
    temperature = {"unit_of_measurement": "°C"}
    hass.states.async_set(ROOM, "22", temperature)
    hass.states.async_set(
        CLIMATE, "heat", {**ATTRS, "temperature": 23, "current_temperature": 22}
    )
    with patch(
        "custom_components.climatiq.coordinator._shared_device", return_value="shared"
    ):
        await refresh(hass, entry)
        for tick in range(1, 9):
            freezer.tick(timedelta(seconds=240))
            hass.states.async_set(
                "sensor.room_humidity", str(50 + tick), {"unit_of_measurement": "%"}
            )
            hass.states.async_set(
                CLIMATE,
                "heat",
                {
                    **ATTRS,
                    "temperature": 23,
                    "current_temperature": 22 + (rise if tick == 2 else 0),
                },
            )
            await refresh(hass, entry)
            if 300 < tick * 240 <= 1800:
                quality = entry.runtime_data.room_quality[CLIMATE]
                assert quality["status"] == ("holding" if rise else "last_known")
                assert quality["weight"] == 0
        q = entry.runtime_data.room_quality[CLIMATE]
        assert q["status"] == ("stale" if rise else "holding")
        assert not writes
        hass.states.async_set(ROOM, "22.1", temperature)
        await refresh(hass, entry)
        assert entry.runtime_data.native.status(CLIMATE) == ("active", None)
        assert not writes


@pytest.mark.parametrize("age", [301, 1740, 1800])
@pytest.mark.parametrize("room,target", [(19, 22.5), (25, 21.5)])
async def test_last_known_single_real_report_allows_only_one_step(
    hass, plant, freezer, age, room, target
):
    entry, writes, requests = plant
    hass.states.async_set(ROOM, str(room), {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    original = hass.states.get(ROOM)
    samples = tuple(entry.runtime_data.samples[CLIMATE])
    assert not writes
    freezer.tick(timedelta(seconds=age))
    await refresh(hass, entry)
    assert writes == [{"entity_id": CLIMATE, "temperature": target}]
    assert requests[-1]["units"][0]["last_known"] is True
    # All rooms wait briefly for the device to confirm a pending command.
    assert entry.runtime_data.native.data["pending"]["entity"] == CLIMATE
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": target})
    await hass.async_block_till_done()
    assert entry.runtime_data.native.status(CLIMATE) == ("active", None)
    # Expire the cooldown, but never refresh the room's physical report.
    for seconds in (0, min(1, 1800 - age), max(0, 1800 - age - 1)):
        freezer.tick(timedelta(seconds=seconds))
        await refresh(hass, entry)
        assert len(writes) == 1
    assert hass.states.get(ROOM) is original
    assert tuple(entry.runtime_data.samples[CLIMATE]) == samples
    assert CLIMATE not in entry.runtime_data.native.data["paused"]


async def test_fresh_step_consumes_last_known_report_budget(hass, plant, freezer):
    entry, writes, _ = plant
    for _ in range(3):
        freezer.tick(timedelta(seconds=120))
        hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        if writes:
            break
    assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    for seconds in (301, 600, 899):
        freezer.tick(timedelta(seconds=seconds))
        await refresh(hass, entry)
        assert len(writes) == 1
        assert entry.runtime_data.room_quality[CLIMATE]["status"] == "last_known"


async def test_last_known_never_overwrites_manual_target(hass, plant, freezer):
    entry, writes, _ = plant
    await refresh(hass, entry)
    freezer.tick(timedelta(seconds=301))
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert entry.runtime_data.native.status(CLIMATE)[0] == "paused"
    freezer.tick(timedelta(seconds=900))
    await refresh(hass, entry)
    assert writes == []
    assert hass.states.get(CLIMATE).attributes["temperature"] == 23


async def test_last_known_cannot_start_an_off_device(hass, plant, freezer):
    entry, writes, requests = plant
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": [CLIMATE]}
    )
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "hvac_modes": ["heat", "off"]})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    freezer.tick(timedelta(seconds=301))
    await refresh(hass, entry)
    assert not requests[-1]["units"][0].get("last_known", False)
    assert writes == []


async def test_last_known_rejects_economy_even_with_favorable_validated_plan(
    hass, plant, freezer
):
    # Reuse the real favorable-plan/thermal-validation path and its hardware
    # spies, rather than a second setup or a fabricated economic command.
    from integration_tests.test_economic import test_live_economy_path

    await test_live_economy_path(hass, plant, freezer, "stale_room")
    entry, writes, requests = plant
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "last_known"
    assert entry.runtime_data.native.status(CLIMATE) == ("active", None)
    assert requests[-1]["units"][0]["last_known"] is True
    assert "economic_step" not in requests[-1]["units"][0]
    assert writes == []


async def test_range_with_poll_jitter_and_manual_refresh(hass, plant):
    entry, _, _ = plant
    model = Learning(hass, entry, {CLIMATE: ThermalModel()})
    start = dt_util.utcnow().timestamp() // 300 * 300 - 3 * 86400
    for day in range(3):
        polls = [30.05 * i + 12 for i in range(120)]
        for offset in sorted([*polls, 1201]):
            at = start + day * 86400 + offset
            model.record(
                CLIMATE,
                at,
                22,
                {"mode": "heat", "setpoint_c": 25, "room_reported_at": at - 1},
            )
    assert model.suggestions[CLIMATE]["status"] == "supported_observation"


@pytest.mark.parametrize("mismatch", [{"schema": 2}, {"entry_id": "other"}])
async def test_mismatched_checkpoint_is_preserved_and_replaced(hass, plant, mismatch):
    entry, _, _ = plant
    model = Learning(hass, entry, {CLIMATE: ThermalModel()})
    bad = {"schema": 1, "entry_id": entry.entry_id, "rooms": {}, **mismatch}
    await model.storage.async_save(bad)
    await model.load()
    assert model.writable
    assert model.diagnostics(CLIMATE, None)["thermal_history"] == "checkpoint_mismatch"
    model.record(
        CLIMATE, dt_util.utcnow().timestamp(), 22, {"mode": "heat", "setpoint_c": 23}
    )
    await model.save(force=True)
    assert await store(hass, entry.entry_id, rejected=True).async_load() == bad
    restored = Learning(hass, entry, {CLIMATE: ThermalModel()})
    await restored.load()
    assert restored.sources[CLIMATE] == "restored"
    assert len(restored.rows[CLIMATE]) == 1


@pytest.mark.parametrize("plant", [{"humidity": "sensor.room_humidity"}], indirect=True)
@pytest.mark.parametrize("scenario", ["re_report", "on_change", "rise_before_room"])
async def test_heater_rise_veto_with_sparse_updates(hass, plant, freezer, scenario):
    entry, _, _ = plant
    attrs = {**ATTRS, "temperature": 23, "current_temperature": 22}
    hass.states.async_set(CLIMATE, "heat", attrs)
    with patch(
        "custom_components.climatiq.coordinator._shared_device", return_value="shared"
    ):
        await refresh(hass, entry)
        if scenario == "rise_before_room":
            freezer.tick(timedelta(seconds=10))
            attrs = {**attrs, "current_temperature": 24}
            hass.states.async_set(CLIMATE, "heat", attrs)
        freezer.tick(timedelta(seconds=420 if scenario == "on_change" else 15))
        hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
        freezer.tick(timedelta(seconds=5))
        if scenario != "on_change":
            hass.states.async_set(CLIMATE, "heat", attrs)
        if scenario == "on_change":
            await refresh(hass, entry)
        freezer.tick(timedelta(seconds=10))
        hass.states.async_set(CLIMATE, "heat", {**attrs, "current_temperature": 24})
        await refresh(hass, entry)
        for tick in range(8):
            freezer.tick(timedelta(seconds=240))
            hass.states.async_set(
                "sensor.room_humidity", str(51 + tick), {"unit_of_measurement": "%"}
            )
            await refresh(hass, entry)
        assert entry.runtime_data.room_quality[CLIMATE]["status"] == (
            "holding" if scenario == "rise_before_room" else "stale"
        )
