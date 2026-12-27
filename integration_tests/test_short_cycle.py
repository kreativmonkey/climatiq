"""Learned short-cycling drives: evidence, attribution, fading and every caller."""

from copy import deepcopy
from datetime import timedelta
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq.core.mpc_policy import plan
from custom_components.climatiq.core.short_cycle import CycleGuard, holds
from custom_components.climatiq.diagnostics import async_get_config_entry_diagnostics
from custom_components.climatiq.inference import PlantEstimator
from custom_components.climatiq.learning import Learning
from custom_components.climatiq.mpc import _options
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
    ATTRS as NATIVE_ATTRS,
    CLIMATE as NATIVE,
    ROOM as NATIVE_ROOM,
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
        self.guard = guard or CycleGuard()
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

    def held(self, setpoint=23.0, target=22.5, head=23.0, room=22.0, entity=A):
        return holds(
            {
                "setpoint_c": setpoint,
                "room_c": room,
                "max_c": 22.5,
                "cycling": self.guard.zone(entity, head, room, self.at),
            },
            target,
        )


def test_repeated_cycles_hold_only_a_lowering_onto_that_drive():
    plant = Plant()
    assert plant.guard.zone(A, 23.0, 22.0, 0) is None
    assert not plant.cycles(1).held() and not Plant().cycles(2).held()
    plant = Plant().cycles(3)
    assert plant.held()
    # Raising, a clearly higher drive and a hot room stay free.
    assert not plant.held(setpoint=22.0, target=22.5)
    assert not plant.held(setpoint=24.0, target=23.5)
    assert not plant.held(room=22.6)
    # The limit is a drive, not a setpoint: it moves with the unit's reading.
    later = Plant(plant.guard, plant.at + 3600)
    assert later.held(setpoint=24.0, target=23.5, head=24.0)
    assert not later.held(head=None)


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


def options(guard, at, setpoint, head, room=22.3, command=None, **profile):
    native = SimpleNamespace(
        _fresh=lambda i: True,
        _unused_report=lambda i: True,
        fan=SimpleNamespace(config={}),
        entry=SimpleNamespace(data={}),
    )
    frame_unit = {
        "entity": A,
        "mode": "heat",
        "room_c": room,
        "min_c": 21.5,
        "max_c": 22.5,
        "target_c": 22.0,
        "setpoint_c": setpoint,
        "fan": 40,
        "trend": 0.0,
        "fresh": True,
        "options": [],
        "cycling": guard.zone(A, head, room, at),
    }
    p = {
        "blocked": False,
        "mode": "heat",
        "step_c": 0.5,
        "device_min_c": 16,
        "device_max_c": 30,
        "head_c": head,
        "samples": [[90, room], [0, room]],
        **profile,
    }
    _options(native, 0, p, frame_unit, None, command)
    return frame_unit


def test_evening_replay_learns_then_holds_the_next_lowering():
    guard, estimator = CycleGuard(), PlantEstimator()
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
    lowered = {"setpoint_c": 23.0}
    before = options(guard, at, 23.5, 23.5)
    assert lowered in before["options"] and "held" not in before
    at = evening(guard, estimator, at, 23.0, 23.5, True, 60)
    # Neither another step down now, nor the same step after recovering.
    after = options(guard, at, 23.0, 23.5)
    assert {"setpoint_c": 22.5} not in after["options"]
    assert after["held"] == "short_cycling"
    at = evening(guard, estimator, at, 23.5, 23.5, False, 60)
    after = options(guard, at, 23.5, 23.5)
    assert lowered not in after["options"] and after["held"] == "short_cycling"
    # Too warm: the correction and the planner's own step are back.
    assert lowered in options(guard, at, 23.5, 23.5, room=22.8)["options"]
    correction = {"index": 0, "from_c": 23.5, "to_c": 23.0}
    hot = options(guard, at, 23.5, 23.5, room=22.8, command=correction)
    assert hot["options"] == [lowered] and "held" not in hot


def test_response_target_is_held_too():
    guard = Plant().cycles(4).guard
    targets = {"hold": 22.5, "strong": 25.0}
    with patch(
        "custom_components.climatiq.mpc.device_response.targets", return_value=targets
    ):
        free = options(CycleGuard(), 3000, 24.0, 23.0)
        held = options(guard, 3000, 24.0, 23.0)
    assert free["response_targets"] == targets
    assert held["response_targets"] == {"strong": 25.0}
    assert {"setpoint_c": 22.5} in free["options"]
    assert {"setpoint_c": 22.5} not in held["options"]
    assert held["held"] == "short_cycling"


@pytest.mark.parametrize("start", ["options", "coarse"])
def test_rollout_never_plans_a_held_step(start):
    """A predictor that rewards lowering still may not cross the learned zone."""
    guard = Plant().cycles(6).guard
    base = {
        "entity": A,
        "mode": "heat",
        "room_c": 22.4,
        "min_c": 21.5,
        "max_c": 22.5,
        "target_c": 21.6,
        "setpoint_c": 23.0,
        "fan": 40,
        "trend": 0.0,
        "step_c": 0.5,
        "options": [{"setpoint_c": 22.5}] if start == "options" else [],
    }

    def predictor(state, frame, actions):
        return {
            "rooms_c": [u["room_c"] for u in actions],
            "power_w": 200 * (actions[0]["setpoint_c"] - 15),
            "confidence": 1,
        }

    def lowest(cycling):
        frame = {
            "ts": 1000.0,
            "units": [{**base, "cycling": cycling}],
            "outdoor_c": 0.0,
            "power_w": 500.0,
        }
        window = [{"price": 0.5, "solar_kw": 0, "outdoor_c": 0}] * 96
        steps = plan({}, frame, window, None, predictor=predictor)["steps"]
        return min(s["change"].get("setpoint_c", 23.0) for s in steps)

    assert lowest(None) < 23.0
    assert lowest(guard.zone(A, 23.0, 22.4, 4000)) == 23.0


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
    assert set(guard.state) == {A} and guard.summary(A, 3600)["status"] == "avoiding"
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
    steady = {"head": 24.0, "room": 22.0}
    assert plant.held(setpoint=23.0, target=22.5, **steady)
    assert not plant.held(setpoint=24.0, target=23.5, **steady)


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
            plant = Plant(CycleGuard(), plant.at)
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
    assert plant.held()
    # Steady running at a higher drive says nothing about the lower one.
    plant.run(600, "running", [unit(setpoint=23.5)])
    assert plant.held()
    plant.run(120, "running")
    assert not plant.held()


def test_evidence_is_bounded_and_fades():
    plant = Plant().cycles(200)
    (record,) = plant.guard.state.values()
    assert sum(record["bins"].values()) <= 6
    plant.at += 10 * DAY
    assert plant.held()
    plant.at += 20 * DAY
    assert not plant.held()
    for i in range(400):
        plant.cycles(1, [unit(setpoint=16 + i % 29 / 2)])
    assert len(json.dumps(plant.guard.state)) < 2000


def test_state_round_trip_drops_only_invalid_records():
    plant = Plant().cycles(4)
    good = plant.guard.state[A]
    saved = json.loads(json.dumps(plant.guard.state))
    other = CycleGuard()
    other.restore(saved, [A, B], plant.at)
    assert other.state == plant.guard.state
    assert Plant(other, plant.at).held()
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
    assert summary["status"] == "avoiding" and summary["evidence"] > 3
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
    assert info["status"] == "avoiding" and info["reason"] is None
    learned = deepcopy(coordinator.learning.cycles.state)
    assert set(learned) == {CLIMATE}
    await coordinator.learning.save(force=True)
    again = Learning(hass, entry, dict(coordinator.thermal_models))
    await again.load()
    assert again.cycles.state == learned and again.rows[CLIMATE]
    # A damaged record costs neither the room history nor control.
    saved = await again.storage.async_load()
    await again.storage.async_save({**saved, "short_cycles": {CLIMATE: "x"}})
    broken = Learning(hass, entry, dict(coordinator.thermal_models))
    await broken.load()
    assert broken.cycles.state == {} and broken.writable
    assert broken.rows[CLIMATE] == again.rows[CLIMATE]


async def test_failing_guard_never_costs_an_update(hass, plant):
    entry, _, _ = plant
    entry.runtime_data.estimator = PlantEstimator()
    with patch.object(CycleGuard, "observe", side_effect=ValueError("synthetic")):
        await native_refresh(hass, entry)
    assert entry.runtime_data.last_update_success and entry.runtime_data.native.online


def warnings(caplog):
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and "climatiq" in r.name
    ]


def teach(coordinator, entity, setpoint, head):
    """Fresh evidence at the drive of this setpoint."""
    now = dt_util.utcnow().timestamp()
    units = [unit(entity, setpoint, head)]
    learned = Plant(at=now - 4000).cycles(5, units).guard.state
    coordinator.learning.cycles.restore(learned, [entity], now)
    assert coordinator.learning.cycles.state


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
@pytest.mark.parametrize("learned", [False, True])
async def test_mpc_holds_the_step_and_reports_why(
    hass, fan_plant, freezer, learned, caplog
):
    entry, writes, *_ = fan_plant
    coordinator = entry.runtime_data
    if learned:
        teach(coordinator, CLIMATE, 23.0, 23.5)

    def lowest(model, frame, window, export, **kwargs):
        change = min(
            (o for o in frame["units"][0]["options"] if o.get("setpoint_c", 99) < 23.5),
            key=lambda o: o["setpoint_c"],
            default={},
        )
        return {
            "index": 0 if change else None,
            "change": change,
            "power_w": [500] * 8,
            "rooms_c": [[22.2]] * 8,
            "steps": [],
            "reason": "less_heat" if change else "hold",
            "confidence": 1,
        }

    with patch("custom_components.climatiq.core.mpc_policy.plan", side_effect=lowest):
        meters(hass)
        hass.states.async_set(ROOM, "22.2", ROOM_ATTRS)
        await refresh(hass, entry)
        await observe(hass, entry, freezer, 240, "22.2")
    native = coordinator.native
    assert native.online and native.mpc.diagnostics["status"] == "active"
    info = coordinator.data[0]["short_cycling"]
    if not learned:
        assert writes == [
            ("set_temperature", {"entity_id": CLIMATE, "temperature": 23.0})
        ]
        assert info["status"] == "collecting" and info["reason"] is None
        return
    assert not writes
    assert info["status"] == "avoiding" and info["reason"] == "short_cycling"
    assert native.status(CLIMATE)[0] == "active"
    assert not warnings(caplog)
    export = await async_get_config_entry_diagnostics(hass, entry)
    assert export["rooms"][0]["short_cycling"] == info
    assert CLIMATE not in json.dumps(export)


@pytest.mark.parametrize("learned", [False, True])
async def test_economic_return_is_held_and_hands_over(
    hass, plant, freezer, learned, caplog
):
    entry, writes, requests = plant
    coordinator = entry.runtime_data
    native = coordinator.native
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "economic_control": True}
    )
    attrs = {**NATIVE_ATTRS, "temperature": 22.5, "current_temperature": 22.5}
    hass.states.async_set(NATIVE, "heat", attrs)
    await hass.async_block_till_done()
    native.data["paused"].clear()
    if learned:
        teach(coordinator, NATIVE, 22.0, 22.5)
    coordinator.samples[NATIVE].clear()
    for _ in range(2):
        freezer.tick(timedelta(seconds=120))
        hass.states.async_set(NATIVE_ROOM, "21.0", {"unit_of_measurement": "°C"})
        native.advance = (NATIVE, native.data["observed"][NATIVE], dt_util.utcnow())
        await native_refresh(hass, entry)
    assert native.online
    if not learned:
        assert writes == [{"entity_id": NATIVE, "temperature": 22.0}]
        return
    assert not writes and "economic_step" not in requests[-1]["units"][0]
    # Normal control and the planner must not wait for a return that is held.
    assert native.advance is None
    assert native.economic_status[NATIVE] == "held_short_cycling"
    assert native.held == {NATIVE: "short_cycling"}
    assert not warnings(caplog)


async def test_backend_correction_above_the_band_ignores_the_zone(hass, plant, freezer):
    entry, writes, _ = plant
    coordinator = entry.runtime_data
    attrs = {**NATIVE_ATTRS, "temperature": 23, "current_temperature": 23.5}
    hass.states.async_set(NATIVE, "heat", attrs)
    await hass.async_block_till_done()
    coordinator.native.data["paused"].clear()
    teach(coordinator, NATIVE, 22.5, 23.5)
    coordinator.samples[NATIVE].clear()
    for _ in range(2):
        freezer.tick(timedelta(seconds=120))
        hass.states.async_set(NATIVE_ROOM, "24.5", {"unit_of_measurement": "°C"})
        await native_refresh(hass, entry)
    assert writes == [{"entity_id": NATIVE, "temperature": 22.5}]
    assert coordinator.native.online
