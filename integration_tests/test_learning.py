"""Cross-check history loading and rollback against the HA device adapter."""

from datetime import timedelta
import json
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from scripts.prepare_history import prepare
from custom_components.climatiq.learning import Learning
from custom_components.climatiq.thermal import ThermalModel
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


async def test_silent_channel_holds_without_inventing_reports(hass, plant, freezer):
    entry, writes, requests = plant
    hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    coordinator = entry.runtime_data
    samples = list(coordinator.samples[CLIMATE])
    for seconds in (301, 479, 120):
        freezer.tick(timedelta(seconds=seconds))
        await refresh(hass, entry)
        quality = coordinator.room_quality[CLIMATE]
        assert quality["status"] == "holding" and quality["weight"] == 0
        assert coordinator.native.status(CLIMATE) == ("holding", None)
        assert list(coordinator.samples[CLIMATE]) == samples
        assert requests[-1]["units"][0]["blocked"]
        assert not writes
    freezer.tick(timedelta(seconds=1))
    await refresh(hass, entry)
    assert coordinator.room_quality[CLIMATE]["status"] == "stale"
    assert coordinator.native.status(CLIMATE) == ("blocked", None)
    hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
    await refresh(hass, entry)
    assert coordinator.native.status(CLIMATE) == ("active", None)
    assert not writes


@pytest.mark.parametrize(
    "plant", [{"min_c": 21.5, "max_c": 22.5, "setpoint_margin_c": 2}], indirect=True
)
async def test_grace_defers_failure_rollback_only_until_15_minutes(
    hass, plant, freezer
):
    entry, writes, requests = plant
    for _ in range(10):
        freezer.tick(timedelta(minutes=2))
        hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        if writes:
            break
    assert writes[-1]["temperature"] == 23.5
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23.5})
    await hass.async_block_till_done()
    for _ in range(5):
        freezer.tick(timedelta(minutes=3))
        await refresh(hass, entry)
    assert len(writes) == 1 and entry.runtime_data.native.status(CLIMATE) == (
        "holding",
        None,
    )
    freezer.tick(timedelta(seconds=1))
    await refresh(hass, entry)
    assert writes[-1]["temperature"] == 23
    assert requests[-1]["units"][0]["rollback_c"] == 23
