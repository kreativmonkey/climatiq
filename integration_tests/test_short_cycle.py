"""Learned short-cycling drives: evidence, attribution, fading and every caller."""

from copy import deepcopy
import json
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq.ha_host import HomeAssistantHost
from custom_components.climatiq.core.short_cycle import CycleObserver
from custom_components.climatiq.diagnostics import async_get_config_entry_diagnostics
from custom_components.climatiq.inference import PlantEstimator
from custom_components.climatiq.learning import Learning
from integration_tests.test_fan_native import (
    CLIMATE,
    ROOM,
    ROOM_ATTRS,
    fan_plant as fan_plant,
    observe,
    refresh,
)
from integration_tests.test_mpc_live import meters
from integration_tests.test_native import (
    plant as plant,
    refresh as native_refresh,
)

A, B = "climate.a", "climate.b"
DAY = 86400


def unit(entity=A, setpoint=22.5, head=23.0, mode="heat", active=None):
    return {
        "entity": entity,
        "mode": mode,
        "setpoint_c": setpoint,
        "head_c": head,
        "active": active,
    }


class Plant:
    """Feed a guard with one observation every 30 seconds."""

    def __init__(self, guard=None, at=0):
        self.guard = guard or CycleObserver()
        self.at = at

    def run(self, minutes, compressor, units=None, defrost="inactive"):
        for _ in range(int(minutes * 2)):
            self.at += 30
            self.guard.observe(
                self.at,
                deepcopy(units or [unit()]),
                compressor=compressor,
                defrost=defrost,
                short_s=600,
            )
        return self

    def cycles(self, count, units=None, on=5, off=5):
        """The first stop only anchors the count, as after a restart."""
        self.run(on, "running", units).run(off, "idle", units)
        for _ in range(count):
            self.run(on, "running", units).run(off, "idle", units)
        return self

    def cycled(self, drive=-0.5, entity=A):
        """Whether this drive lies in a reported zone."""
        zones = self.guard.summary(entity, self.at)["drive_zones_k"]
        return any(low <= drive < high for low, high in zones)


def test_repeated_cycles_report_only_that_drive():
    assert not Plant().cycles(1).cycled() and not Plant().cycles(2).cycled()
    plant = Plant().cycles(3)
    assert plant.cycled() and not plant.cycled(0.5)


def evening(guard, estimator, at, setpoint, head, cycling, minutes):
    """Synthetic meter of a plant whose minimum output exceeds the demand."""
    for step in range(minutes * 2):
        at += 30
        on = not cycling or step % 20 < 10
        result = estimator.update(
            at,
            power_w=500 if on else 20,
            power_at=at,
            heating=True,
            running=None,
            defrost=None,
            rate=0.5,
            humidity_known=True,
        )
        guard.observe(
            at,
            [unit(setpoint=setpoint, head=head + (0.5 if step % 4 < 2 else -0.5))],
            compressor=result["compressor_state"],
            defrost=result["defrost_state"],
            short_s=600,
        )
    return at


def test_evening_replay_reports_only_the_cycling_setpoint():
    guard, estimator = CycleObserver(), PlantEstimator()
    # An idle spell with heating off calibrates the estimated compressor state.
    at = 0
    for at in range(30, 301, 30):
        estimator.update(
            at,
            power_w=20,
            power_at=at,
            heating=False,
            running=None,
            defrost=None,
            rate=None,
            humidity_known=True,
        )
    at = evening(guard, estimator, at, 23.5, 23.5, False, 120)
    assert guard.summary(A, at)["status"] == "collecting"
    at = evening(guard, estimator, at, 23.0, 23.5, True, 60)
    assert guard.summary(A, at)["status"] == "detected"
    assert Plant(guard, at).cycled(-1.0)


def test_several_heating_units_need_an_identifying_activity():
    both = [unit(), unit(B, 21.0, 22.0)]
    assert not Plant().cycles(6, both).guard.state
    both = [unit(active=True), unit(B, 21.0, 22.0, active=True)]
    assert not Plant().cycles(6, both).guard.state
    both = [unit(active=True), unit(B, 21.0, 22.0, active=None)]
    assert not Plant().cycles(6, both).guard.state
    both = [unit(active=True), unit(B, 21.0, 22.0, active=False)]
    assert set(Plant().cycles(6, both).guard.state) == {A}
    single = [unit(), unit(B, 21.0, 22.0, mode="off", active=False)]
    assert set(Plant().cycles(6, single).guard.state) == {A}
    # Cooling elsewhere leaves the meter ambiguous.
    mixed = [unit(), unit(B, mode="cool")]
    assert not Plant().cycles(6, mixed).guard.state


def swinging(served=1.0, other=0.0, cycles=5, reading=22.0):
    """Two units in heat mode whose gateway derives activity from the mode."""
    plant = Plant()

    def spell(minutes, compressor, high):
        units = [
            unit(setpoint=22.5, head=23.0 + served * high, active=True),
            unit(
                B,
                20.0,
                None if reading is None else reading + other * high,
                active=True,
            ),
        ]
        plant.run(minutes, compressor, units)

    for _ in range(cycles + 1):
        spell(2, "running", False)
        spell(5, "running", True)
        spell(1, "idle", True)
        spell(2, "idle", False)
    return plant


def test_the_reading_that_follows_the_cycle_names_the_served_unit():
    guard = swinging().guard
    assert set(guard.state) == {A} and guard.summary(A, 3600)["status"] == "detected"
    assert set(swinging(other=0.1).guard.state) == {A}
    assert set(swinging(served=0.0, other=1.0).guard.state) == {B}


@pytest.mark.parametrize(
    "case",
    [
        {"other": 1.0},
        {"other": 0.5},
        {"served": 0.0},
        {"served": 0.1},
        {"served": -1.0},
        {"reading": None},
    ],
)
def test_no_single_follower_teaches_nothing(case):
    assert not swinging(**case).guard.state


def test_steady_running_of_several_units_is_no_counter_evidence():
    plant = swinging()
    before = plant.guard.summary(A, plant.at)["evidence"]
    both = [unit(head=24.0, active=True), unit(B, 20.0, 22.0, active=True)]
    plant.run(180, "running", both)
    assert plant.guard.summary(A, plant.at)["evidence"] == before


def test_steady_and_cycling_operation_stay_distinguishable():
    """While cycling the average reading falls. Its peak stays comparable."""
    plant = swinging()
    assert plant.cycled(-1.5) and not plant.cycled(-0.5)


def interrupted(event):
    plant = Plant().run(5, "running").run(5, "idle")
    for i in range(6):
        plant.run(2.5, "running")
        if event == "gap":
            plant.at += 200
        elif event == "uncertain":
            plant.run(0.5, "uncertain")
        elif event in ("possible", "active"):
            plant.run(2, "running", defrost=event)
        elif event == "mode":
            plant.run(2, "idle", [unit(mode="off")])
        elif event == "setpoint":
            plant.run(2, "running", [unit(setpoint=22.5 + (i + 1) / 2)])
        elif event == "restart":
            plant = Plant(CycleObserver(), plant.at)
        elif event == "no_head":
            plant.run(2, "running", [unit(head=None)])
        elif event == "other_unit":
            plant.run(2, "running", [unit(), unit(B, mode="off")])
        plant.run(2.5, "running").run(5, "idle")
    return plant


def test_uninterrupted_reference_does_learn():
    assert interrupted(None).guard.state


@pytest.mark.parametrize(
    "event",
    [
        "gap",
        "uncertain",
        "possible",
        "active",
        "mode",
        "setpoint",
        "restart",
        "no_head",
        "other_unit",
    ],
)
def test_other_causes_of_a_stop_are_no_evidence(event):
    assert not interrupted(event).guard.state


def test_rare_starts_and_long_runs_are_no_short_cycling():
    assert not Plant().cycles(6, on=5, off=40).guard.state
    assert not Plant().cycles(6, on=12, off=5).guard.state


def test_continuous_running_is_counter_evidence():
    plant = Plant().cycles(3)
    assert plant.cycled()
    # Steady running at a higher drive says nothing about the lower one.
    plant.run(600, "running", [unit(setpoint=23.5)])
    assert plant.cycled()
    plant.run(120, "running")
    assert not plant.cycled()


def test_evidence_is_bounded_and_fades():
    plant = Plant().cycles(200)
    (record,) = plant.guard.state.values()
    assert sum(record["bins"].values()) <= 6
    plant.at += 10 * DAY
    assert plant.cycled()
    plant.at += 20 * DAY
    assert not plant.cycled()
    for i in range(400):
        plant.cycles(1, [unit(setpoint=16 + i % 29 / 2)])
    assert len(json.dumps(plant.guard.state)) < 2000


def test_state_round_trip_drops_only_invalid_records():
    plant = Plant().cycles(4)
    good = plant.guard.state[A]
    saved = json.loads(json.dumps(plant.guard.state))
    other = CycleObserver()
    other.restore(saved, [A, B], plant.at)
    assert other.state == plant.guard.state
    assert Plant(other, plant.at).cycled()
    for bad in (
        None,
        [],
        {"at": good["at"]},
        {**good, "at": plant.at + 10 * DAY},
        {**good, "at": float("nan")},
        {**good, "at": True},
        {**good, "bins": {"x": 1.0}},
        {**good, "bins": {"999": 1.0}},
        {**good, "bins": {"-2": -1.0}},
        {**good, "bins": {"-2": 1e9}},
        {**good, "bins": {"-2": "3"}},
    ):
        other.restore({A: bad, B: good, "climate.removed": good}, [A, B], plant.at)
        assert other.state == {B: good}, bad
    for bad in (None, [], "garbage", 7):
        other.restore(bad, [A, B], plant.at)
        assert other.state == {}


def test_summary_is_compact():
    plant = Plant()
    empty = {"status": "collecting", "evidence": 0.0, "drive_zones_k": []}
    assert plant.guard.summary(A, 0) == empty
    summary = plant.cycles(4).guard.summary(A, plant.at)
    assert summary["status"] == "detected" and summary["evidence"] > 3
    ((low, high),) = summary["drive_zones_k"]
    assert low <= -0.5 < high


LIVE = {
    "config": {"fan_control": False, "compressor_running": "binary_sensor.motor"},
    "attrs": {"temperature": 22.5, "current_temperature": 23},
}


@pytest.mark.parametrize("fan_plant", [LIVE], indirect=True)
async def test_coordinator_learns_stores_and_restores(hass, fan_plant, freezer):
    entry, writes, *_ = fan_plant
    coordinator = entry.runtime_data
    for minute in range(50):
        motor = "on" if minute % 10 < 5 else "off"
        hass.states.async_set("binary_sensor.motor", motor)
        await observe(hass, entry, freezer, 60, "22.0")
    assert not writes
    info = coordinator.data[0]["short_cycling"]
    assert info["status"] == "detected"
    assert set(info) == {"status", "evidence", "drive_zones_k"}
    learned = deepcopy(coordinator.learning.cycles.state)
    assert set(learned) == {CLIMATE}
    await coordinator.learning.save(force=True)
    again = Learning(
        HomeAssistantHost(hass, entry), entry, dict(coordinator.thermal_models)
    )
    await again.load()
    assert again.cycles.state == learned and again.rows[CLIMATE]
    # A damaged record costs neither the room history nor control.
    saved = await again.storage.async_load()
    await again.storage.async_save({**saved, "short_cycles": {CLIMATE: "x"}})
    broken = Learning(
        HomeAssistantHost(hass, entry), entry, dict(coordinator.thermal_models)
    )
    await broken.load()
    assert broken.cycles.state == {} and broken.writable
    assert broken.rows[CLIMATE] == again.rows[CLIMATE]


async def test_failing_guard_never_costs_an_update(hass, plant):
    entry, _, _ = plant
    entry.runtime_data.estimator = PlantEstimator()
    with patch.object(CycleObserver, "observe", side_effect=ValueError("synthetic")):
        await native_refresh(hass, entry)
    assert entry.runtime_data.last_update_success and entry.runtime_data.native.online


MPC = {
    "config": {
        "mpc_control": True,
        "fan_control": False,
        "outdoor_temperature": "sensor.mpc_outdoor",
        "power_sensor": "sensor.mpc_meter",
    },
    "attrs": {"temperature": 23.5, "current_temperature": 23.5},
}


@pytest.mark.parametrize("fan_plant", [MPC], indirect=True)
async def test_detected_cycling_never_withholds_a_step(hass, fan_plant, freezer):
    entry, writes, *_ = fan_plant
    coordinator = entry.runtime_data
    now = dt_util.utcnow().timestamp()
    learned = Plant(at=now - 4000).cycles(5, [unit(CLIMATE, 23.0, 23.5)]).guard.state
    coordinator.learning.cycles.restore(learned, [CLIMATE], now)

    def lower(model, frame, window, export, **kwargs):
        change = {"setpoint_c": 23.0}
        offered = change in frame["units"][0]["options"]
        return {
            "index": 0 if offered else None,
            "change": change if offered else {},
            "power_w": [500] * 8,
            "rooms_c": [[22.2]] * 8,
            "steps": [],
            "reason": "less_heat" if offered else "hold",
            "confidence": 1,
        }

    with patch("custom_components.climatiq.core.mpc_policy.plan", side_effect=lower):
        meters(hass)
        hass.states.async_set(ROOM, "22.2", ROOM_ATTRS)
        await refresh(hass, entry)
        await observe(hass, entry, freezer, 240, "22.2")
    info = coordinator.data[0]["short_cycling"]
    assert info["status"] == "detected"
    assert writes == [("set_temperature", {"entity_id": CLIMATE, "temperature": 23.0})]
    export = await async_get_config_entry_diagnostics(hass, entry)
    assert export["rooms"][0]["short_cycling"] == info


def test_a_contradicting_reading_overrules_the_activity_report():
    """One unit always reports heating while the other one is being served."""
    plant = Plant()

    def spell(minutes, compressor, head):
        units = [unit(active=True), unit(B, 22.5, head, active=False)]
        plant.run(minutes, compressor, units)

    for _ in range(6):
        spell(2, "running", 23.0)
        spell(3, "running", 24.0)
        spell(1, "idle", 24.0)
        spell(4, "idle", 23.0)
    assert A not in plant.guard.state
