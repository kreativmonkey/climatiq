"""Exercise the room regulator used in ClimatIQ previews."""

import json
import math
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.room_regulator import (
    RegulatorConfig,
    RoomInput,
    RoomState,
    RoomTarget,
    regulate,
    time_weighted_temperature,
    trend_k_per_min,
)

NOW = datetime(2026, 12, 2, 20, tzinfo=timezone.utc)
CONFIG = RegulatorConfig()
TARGET = RoomTarget(target_c=22.0, floor_c=21.5, hvac="heat", fan_policy="normal")


def minutes_ago(minutes):
    return NOW - timedelta(minutes=minutes)


def readings(*samples):
    return tuple((minutes_ago(age), temp) for age, temp in samples)


INPUT = RoomInput(
    now=NOW,
    temps=readings((10, 22.0), (0, 22.0)),
    outdoor_c=7.0,
    setpoint_c=22.0,
    heating=True,
    fan_level=1,
    clamp=(16.0, 30.0),
    fan_levels=5,
    max_fan_level=5,
    learning_allowed=False,
    damp_until=None,
)


class TestRoomRegulator(unittest.TestCase):
    def test_preheat_unwind_keeps_one_step_and_waits_for_the_delayed_room(self):
        # H-32/33: a warm raw reading and old hold evidence hid a cold control value.
        for grid in (0.5, 1.0):
            for shift in (0.0, 2.0):
                with self.subTest(grid=grid, shift=shift):
                    cfg = replace(CONFIG, step_c=grid, grid_c=grid)
                    target = replace(
                        TARGET, target_c=21.5 + shift, floor_c=20.5 + shift
                    )
                    base, current = 20 + shift, 24 + shift
                    inp = replace(
                        INPUT,
                        outdoor_c=9,
                        setpoint_c=current,
                        temps=readings(
                            (10, 20.98 + shift), (5, 21.36 + shift), (0, 21.61 + shift)
                        ),
                        control_temp_c=21.19 + shift,
                    )
                    state = RoomState(
                        cold_base_setpoint_c=base,
                        cold_base_floor_c=target.floor_c,
                        cold_base_target_c=target.target_c,
                        cold_base_bucket_c=5,
                        last_step_at=minutes_ago(15),
                        hold_offset={"5.0": -1.5},
                        settled_room_c={"5.0": {str(base): 21.6 + shift}},
                    )
                    decision, state = regulate(cfg, target, inp, state)
                    self.assertEqual(
                        (decision.reason, decision.setpoint_c),
                        ("cold_unwind", current - grid),
                    )
                    self.assertEqual(state.cold_base_setpoint_c, base)
                    for minute in (5, 10, 15):
                        now = NOW + timedelta(minutes=minute)
                        inp = replace(
                            inp,
                            now=now,
                            setpoint_c=current - grid,
                            temps=(*inp.temps, (now, 21.61 + shift + minute * 0.02)),
                        )
                        decision, updated = regulate(cfg, target, inp, state)
                        if minute < cfg.dead_time_min:
                            self.assertEqual(decision.setpoint_c, current - grid)
                            self.assertEqual(updated.last_step_at, state.last_step_at)
                        else:
                            self.assertEqual(
                                (decision.reason, decision.setpoint_c),
                                ("cold_unwind", current - 2 * grid),
                            )

    def test_preheat_unwind_still_releases_proven_excess_when_room_has_recovered(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=21.5, floor_c=20.5)
        for control in (21.7, 22.0, 23.0):
            with self.subTest(control=control):
                inp = replace(
                    INPUT,
                    setpoint_c=24,
                    outdoor_c=9,
                    control_temp_c=control,
                    temps=readings((10, 21), (5, 21.4), (0, 21.9)),
                )
                state = RoomState(
                    cold_base_setpoint_c=20,
                    last_step_at=minutes_ago(15),
                    hold_offset={"5.0": -1.5},
                    settled_room_c={"5.0": {"20.0": 21.6}},
                )
                decision, state = regulate(cfg, target, inp, state)
                self.assertEqual(
                    (decision.reason, decision.setpoint_c), ("cold_unwind", 20)
                )
                self.assertIsNone(state.cold_base_setpoint_c)

    def unwind_trial(self, grid=1):
        cfg = replace(CONFIG, step_c=grid, grid_c=grid)
        target = replace(TARGET, target_c=21.5, floor_c=21.5)
        inp = replace(
            INPUT,
            temps=readings((10, 21.3), (5, 21.6), (0, 21.9)),
            setpoint_c=22 + grid,
            sensor_id="sensor.room",
            learning_allowed=True,
        )
        state = RoomState(
            cold_base_setpoint_c=22,
            last_step_at=minutes_ago(30),
            hold_offset={"5.0": 0.5},
            settled_room_c={"5.0": {"22.0": 21.6, "23.0": 22.0}},
        )
        decision, updated = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 22))
        self.assertEqual(state.settled_room_c["5.0"]["22.0"], 21.6)
        return cfg, target, inp, updated

    def fail_unwind(self, change=None, grid=1):
        cfg, target, inp, state = self.unwind_trial(grid)
        original = state
        for minute, value in ((5, 21.8), (10, 21.6), (15, 21.3), (20, 21.2)):
            now = NOW + timedelta(minutes=minute)
            inp = replace(inp, now=now, temps=(*inp.temps, (now, value)), setpoint_c=22)
            if change:
                inp, target = change(inp, target)
            decision, state = regulate(
                cfg, target, inp, RoomState.from_json(state.to_json())
            )
        self.assertEqual(original.settled_room_c["5.0"]["22.0"], 21.6)
        return cfg, target, inp, decision, state

    def test_failed_confirmed_unwind_disproves_only_its_landing(self):
        cfg, target, inp, decision, state = self.fail_unwind()
        self.assertLess(state.settled_room_c["5.0"]["22.0"], target.floor_c)
        self.assertEqual(state.settled_room_c["5.0"]["23.0"], 22.0)
        self.assertEqual(state.hold_offset, {"5.0": 0.5})
        self.assertEqual(decision.cold_reason, "cold_step")
        now = inp.now + timedelta(minutes=20)
        inp = replace(
            inp,
            now=now,
            setpoint_c=23,
            temps=(
                (now - timedelta(minutes=10), 21.3),
                (now - timedelta(minutes=5), 21.6),
                (now, 21.9),
            ),
        )
        decision, _ = regulate(cfg, target, inp, state)
        self.assertNotEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 22))

    def test_failed_unwind_works_on_half_degree_grid(self):
        _, target, _, _, state = self.fail_unwind(grid=0.5)
        self.assertLess(state.settled_room_c["5.0"]["22.0"], target.floor_c)

    def test_unwind_trial_does_not_disprove_after_context_or_sensor_change(self):
        changes = {
            "unexecuted": lambda i, t: (replace(i, setpoint_c=23), t),
            "external_setpoint": lambda i, t: (replace(i, setpoint_c=24), t),
            "target": lambda i, t: (i, replace(t, target_c=22)),
            "floor": lambda i, t: (i, replace(t, floor_c=21.0)),
            "bucket": lambda i, t: (replace(i, outdoor_c=2), t),
            "fan": lambda i, t: (replace(i, fan_level=2), t),
            "sensor": lambda i, t: (replace(i, sensor_id="sensor.other"), t),
            "learning_disabled": lambda i, t: (replace(i, learning_allowed=False), t),
            "history_reset": lambda i, t: (replace(i, temps=i.temps[-1:]), t),
            "sensor_jump": lambda i, t: (
                replace(i, temps=(*i.temps[:-1], (i.now, 18.0))),
                t,
            ),
            "nonfinite": lambda i, t: (
                replace(i, temps=(*i.temps, (i.now, float("nan")))),
                t,
            ),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                *_, state = self.fail_unwind(change)
                self.assertEqual(state.settled_room_c["5.0"]["22.0"], 21.6)

    def test_stale_sensor_cancels_unwind_trial_without_changing_evidence(self):
        cfg, target, inp, state = self.unwind_trial()
        decision, state = regulate(
            cfg,
            target,
            replace(inp, now=NOW + timedelta(minutes=35), setpoint_c=22),
            state,
        )
        self.assertEqual(decision.reason, "stale_sensor")
        self.assertFalse(state.unwind_trial)
        self.assertEqual(state.settled_room_c["5.0"]["22.0"], 21.6)

    def test_bad_unwind_trial_state_is_ignored(self):
        for trial in (
            None,
            [],
            "broken",
            {"at": "not a date"},
            {"at": NOW.isoformat()},
        ):
            with self.subTest(trial=trial):
                self.assertFalse(
                    RoomState.from_json({"unwind_trial": trial}).unwind_trial
                )

    def test_invalid_latest_sensor_value_is_not_replaced_by_an_old_reading(self):
        for value in (None, True, "unknown", float("nan"), float("inf")):
            with self.subTest(value=value):
                cfg, target, inp, state = self.unwind_trial()
                now = NOW + timedelta(minutes=5)
                decision, state = regulate(
                    cfg,
                    target,
                    replace(
                        inp, now=now, setpoint_c=22, temps=(*inp.temps, (now, value))
                    ),
                    state,
                )
                self.assertEqual(
                    (decision.reason, decision.setpoint_c), ("stale_sensor", 22)
                )
                self.assertFalse(state.unwind_trial)
                self.assertEqual(state.settled_room_c["5.0"]["22.0"], 21.6)
                now += timedelta(minutes=30)
                recovered = replace(
                    inp,
                    now=now,
                    setpoint_c=23,
                    temps=(
                        (now - timedelta(minutes=10), 21.3),
                        (now - timedelta(minutes=5), 21.6),
                        (now, 21.9),
                    ),
                )
                state.cold_base_setpoint_c = 22
                decision, _ = regulate(cfg, target, recovered, state)
                self.assertEqual(
                    (decision.reason, decision.setpoint_c), ("cold_unwind", 22)
                )

    def test_december_14_replay_unwinds_both_cold_steps(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0)
        target = replace(TARGET, target_c=21.5, fan_policy="fixed:1")
        start = datetime(2026, 12, 14, 12, 36, tzinfo=timezone.utc)
        observations = {"22.0": 21.612, "23.0": 21.723}
        variants = (
            (1.5, {}),
            (-1.9637502547154178, observations),
            (1.5, observations),
            (-1.9637502547154178, {**observations, "20.0": 21.579, "24.0": 22.262}),
            (1.5, {**observations, "20.0": 21.579, "24.0": 22.262}),
        )
        trace = (
            (0, 21.36),
            (5, 21.36),
            (10, 21.34),
            (15, 21.31),
            (20, 21.29),
            (25, 21.29),
            (30, 21.32),
            (35, 21.31),
            (40, 21.32),
            (45, 21.32),
            (50, 21.30),
            (55, 21.30),
            (60, 21.29),
            (65, 21.29),
            (70, 21.28),
            (75, 21.50),
            (80, 21.70),
            (85, 21.85),
            (90, 21.97),
            (95, 22.11),
            (100, 22.54),
        )
        for offset, settled in variants:
            with self.subTest(offset=offset, settled=settled):
                state = RoomState(
                    hold_offset={"5.0": offset}, settled_room_c={"5.0": settled}
                )
                samples, steps, unwinds = [], [], []
                setpoint = 23.0
                for minute, raw in trace:
                    now = start + timedelta(minutes=minute)
                    samples.append((now, raw))
                    inp = replace(
                        INPUT,
                        now=now,
                        temps=tuple(samples),
                        setpoint_c=setpoint,
                        learning_allowed=True,
                        control_temp_c=time_weighted_temperature(
                            tuple(samples), now, 600
                        ),
                    )
                    decision, state = regulate(cfg, target, inp, state)
                    if decision.setpoint_c != setpoint:
                        setpoint = decision.setpoint_c
                        steps.append((minute, decision.reason, setpoint))
                    if decision.reason == "cold_unwind":
                        unwinds.append((raw, setpoint))
                        if setpoint == 23:
                            self.assertIsNone(state.cold_base_setpoint_c)
                            break
                self.assertEqual(
                    steps[:2], [(5, "cold_step", 24), (25, "cold_step", 25)]
                )
                self.assertTrue(unwinds, steps)
                self.assertLessEqual(unwinds[0][0], 21.85)
                self.assertEqual(unwinds[-1][1], 23)
                self.assertLess(unwinds[-1][0], 22.3)

    def test_cold_unwind_waits_for_raw_floor_and_minimum_interval(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        state = RoomState(cold_base_setpoint_c=23, last_step_at=minutes_ago(5))
        inp = replace(INPUT, temps=readings((5, 21.0), (0, 21.45)), setpoint_c=25)
        decision, updated = regulate(cfg, TARGET, inp, state)
        self.assertNotEqual(decision.reason, "cold_unwind")
        self.assertEqual(updated.cold_base_setpoint_c, 23)

        inp = replace(inp, temps=readings((5, 21.05), (0, 21.5)))
        waiting = replace(state, last_step_at=minutes_ago(4))
        decision, updated = regulate(cfg, TARGET, inp, waiting)
        self.assertEqual((decision.reason, decision.setpoint_c), ("min_interval", 25))
        self.assertEqual(updated.cold_base_setpoint_c, 23)
        decision, _ = regulate(cfg, TARGET, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 24))

    def test_cold_unwind_uses_settled_floor_protection_after_floor_rise(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=22.5, floor_c=22.0)
        inp = replace(
            INPUT, temps=readings((10, 21.7), (5, 22.0), (0, 22.45)), setpoint_c=26
        )
        state = RoomState(
            hold_offset={"5.0": 0.5},
            last_floor_c=20.5,
            last_step_at=minutes_ago(5),
            cold_base_setpoint_c=22,
            cold_base_floor_c=20.5,
            cold_base_target_c=20.5,
            settled_room_c={"5.0": {"23.0": 21.95, "24.0": 22.15, "25.0": 22.8}},
        )
        decision, updated = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 25))
        self.assertIsNotNone(updated.cold_base_setpoint_c)
        now = NOW + timedelta(minutes=5)
        inp = replace(inp, now=now, temps=(*inp.temps, (now, 22.7)), setpoint_c=25)
        decision, updated = regulate(cfg, target, inp, updated)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 24))
        self.assertIsNone(updated.cold_base_setpoint_c)

    def test_cold_unwind_takes_one_grid_step_on_marginal_forecast(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=21.5)
        inp = replace(
            INPUT, temps=readings((10, 21.45), (5, 21.525), (0, 21.6)), setpoint_c=25
        )
        state = RoomState(cold_base_setpoint_c=23, last_step_at=minutes_ago(5))
        decision, state = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 24))
        self.assertEqual(state.cold_base_setpoint_c, 23)
        state = RoomState.from_json(json.loads(json.dumps(state.to_json())))

        now = NOW + timedelta(minutes=4)
        inp = replace(inp, now=now, temps=(*inp.temps, (now, 21.65)), setpoint_c=24)
        decision, state = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("min_interval", 24))

        now += timedelta(minutes=1)
        inp = replace(inp, now=now, temps=(*inp.temps, (now, 21.66)))
        decision, state = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 23))
        self.assertIsNone(state.cold_base_setpoint_c)

    def test_cold_unwind_accepts_floor_evidence_and_respects_the_outdoor_bucket(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        inp = replace(
            INPUT, temps=readings((10, 21.3), (5, 21.6), (0, 22.0)), setpoint_c=26
        )
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(
            cold_base_setpoint_c=24,
            settled_room_c={"5.0": {"24.0": 22.1}},
            last_step_at=minutes_ago(20),
        )
        decision, updated = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 24))
        self.assertIsNone(updated.cold_base_setpoint_c)

        previous_bucket = replace(state, cold_base_bucket_c=5.0)
        inp = replace(inp, outdoor_c=2.0)
        decision, updated = regulate(cfg, target, inp, previous_bucket)
        self.assertEqual(decision.setpoint_c, 26)
        self.assertEqual(updated.cold_base_bucket_c, 5.0)

        previous_bucket = replace(
            previous_bucket,
            last_outdoor_bucket_c=5.0,
            settled_room_c={"0.0": {"24.0": 22.1}},
        )
        decision, updated = regulate(cfg, target, inp, previous_bucket)
        self.assertEqual(decision.setpoint_c, 26)

        now = NOW + timedelta(minutes=5)
        inp = replace(inp, now=now, temps=(*inp.temps, (now, 22.4)))
        decision, updated = regulate(cfg, target, inp, updated)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 24))

    def test_cold_unwind_steps_down_even_without_a_proven_landing(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=21.5, floor_c=21.5)
        inp = replace(
            INPUT, temps=readings((10, 21.1), (5, 21.4), (0, 21.8)), setpoint_c=25
        )
        state = RoomState(
            cold_base_setpoint_c=23,
            settled_room_c={"5.0": {"23.0": 21.4}},
        )
        decision, updated = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("cold_unwind", 24))
        self.assertTrue(updated.cold_unwinding)

        now = NOW + timedelta(minutes=5)
        inp = replace(inp, now=now, temps=(*inp.temps, (now, 22.05)), setpoint_c=24)
        decision, _ = regulate(cfg, target, inp, updated)
        self.assertEqual(decision.setpoint_c, 24)
        self.assertNotEqual(decision.reason, "cold_unwind")

    def test_cold_episode_expires_when_lower_settings_are_known_to_miss_the_floor(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=21.5, fan_policy="fixed:1")
        state = RoomState(
            hold_offset={"5.0": 1.5},
            settled_room_c={"5.0": {"23.0": 21.3, "24.0": 21.4}},
        )
        trace = [21.3] * 8 + [21.45, 21.55, 21.6, 21.62, 21.63]
        trace += [21.65, 21.6, 21.64, 21.62] * 25
        samples = []
        setpoint = 23.0
        for i, raw in enumerate(trace):
            now = NOW + timedelta(minutes=5 * i)
            samples.append((now, raw))
            inp = replace(
                INPUT,
                now=now,
                temps=tuple(samples[-30:]),
                setpoint_c=setpoint,
                control_temp_c=time_weighted_temperature(
                    tuple(samples[-30:]), now, 600
                ),
            )
            decision, state = regulate(cfg, target, inp, state)
            setpoint = decision.setpoint_c
            if i == 7:
                self.assertEqual((setpoint, state.cold_base_setpoint_c), (25, 23))
            if i >= 8:
                self.assertEqual(setpoint, 25)
                self.assertNotEqual(decision.reason, "cold_unwind")
        self.assertIsNone(state.cold_base_setpoint_c)

    def test_cold_unwind_continues_when_the_outdoor_sensor_is_lost(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=21.5, fan_policy="fixed:1")
        state = RoomState(
            hold_offset={"5.0": -1.9637502547154178},
            settled_room_c={"5.0": {"22.0": 21.612, "23.0": 21.723}},
        )
        trace = [21.3] * 8 + [21.5, 21.7, 21.85, 22.0, 22.15, 22.3, 22.5]
        samples, unwinds = [], []
        setpoint = 23.0
        for i, raw in enumerate(trace):
            now = NOW + timedelta(minutes=5 * i)
            samples.append((now, raw))
            inp = replace(
                INPUT,
                now=now,
                temps=tuple(samples),
                setpoint_c=setpoint,
                outdoor_c=7.0 if i < 8 else None,
                control_temp_c=time_weighted_temperature(tuple(samples), now, 600),
            )
            decision, state = regulate(cfg, target, inp, state)
            setpoint = decision.setpoint_c
            if i == 7:
                self.assertEqual((setpoint, state.cold_base_setpoint_c), (25, 23))
            if decision.reason == "cold_unwind":
                unwinds.append((raw, setpoint))
        self.assertEqual(unwinds, [(21.7, 24), (21.85, 23)])
        self.assertIsNone(state.cold_base_setpoint_c)

    def test_cold_episode_expires_without_an_unwind_and_learning_resumes(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=21.5, floor_c=21.5)
        for rate, expires in ((0.0, 15), (0.002, 40)):
            with self.subTest(rate=rate):
                initial = 21.6 if rate == 0 else 21.55
                state = RoomState(
                    cold_base_setpoint_c=23,
                    last_floor_c=21.5,
                    last_step_at=minutes_ago(20),
                    hold_offset={"5.0": 1.5},
                    settled_room_c={"5.0": {"23.0": 21.4}},
                )
                samples = list(readings((5, initial - rate * 5)))
                for minute in range(0, expires + 6, 5):
                    now = NOW + timedelta(minutes=minute)
                    samples.append((now, initial + minute * rate))
                    inp = replace(
                        INPUT,
                        now=now,
                        temps=tuple(samples),
                        setpoint_c=24,
                        learning_allowed=True,
                    )
                    decision, state = regulate(cfg, target, inp, state)
                    self.assertNotEqual(decision.reason, "cold_unwind")
                    self.assertEqual(
                        state.cold_base_setpoint_c, 23 if minute < expires else None
                    )
                    if minute <= expires:
                        self.assertEqual(state.hold_offset["5.0"], 1.5)
                self.assertGreater(state.hold_offset["5.0"], 1.5)

    def test_dead_time_forecast_can_reduce_above_raw_floor_with_lagging_median(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        inp = replace(
            INPUT, temps=readings((10, 20.7), (5, 21.15), (0, 21.6)), setpoint_c=24
        )
        decision, _ = regulate(cfg, TARGET, inp, RoomState())
        self.assertEqual((decision.reason, decision.setpoint_c), ("step_down", 23))

        cfg = replace(cfg, confirm_evals=1)
        brief = replace(inp, temps=readings((4, 21.2), (0, 21.6)))
        decision, state = regulate(cfg, TARGET, brief, RoomState())
        self.assertEqual((decision.reason, decision.setpoint_c), ("confirm_step", 24))
        now = NOW + timedelta(minutes=5)
        brief = replace(brief, now=now, temps=(*brief.temps, (now, 21.95)))
        decision, _ = regulate(cfg, TARGET, brief, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("step_down", 23))

    def test_dead_time_forecast_does_not_reduce_for_noise(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        state = RoomState()
        samples = []
        for i, raw in enumerate((21.6, 21.7, 21.5, 21.7, 21.5, 21.7, 21.6)):
            now = NOW + timedelta(minutes=5 * i)
            samples.append((now, raw))
            inp = replace(INPUT, now=now, temps=tuple(samples), setpoint_c=24)
            decision, state = regulate(cfg, TARGET, inp, state)
            self.assertGreaterEqual(decision.setpoint_c, 24)

    def test_dead_time_forecast_respects_settled_floor_and_response_delay(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        inp = replace(
            INPUT, temps=readings((10, 20.7), (5, 21.15), (0, 21.6)), setpoint_c=25
        )
        state = RoomState(settled_room_c={"5.0": {"23.0": 21.3, "24.0": 22.0}})
        decision, state = regulate(cfg, TARGET, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("step_down", 24))
        now = NOW + timedelta(minutes=5)
        inp = replace(inp, now=now, temps=(*inp.temps, (now, 21.95)), setpoint_c=24)
        decision, _ = regulate(cfg, TARGET, inp, state)
        self.assertEqual(decision.setpoint_c, 24)
        decision, _ = regulate(cfg, TARGET, inp, replace(state, settled_room_c={}))
        self.assertEqual(
            (decision.reason, decision.setpoint_c), ("response_pending", 24)
        )

    def test_dead_time_forecast_needs_floor_evidence_below_the_room_floor(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1)
        target = replace(TARGET, target_c=20.5, floor_c=20.5)
        inp = replace(
            INPUT, temps=readings((10, 20.2), (5, 20.6), (0, 20.95)), setpoint_c=21
        )
        decision, _ = regulate(cfg, target, inp, RoomState())
        self.assertEqual(decision.setpoint_c, 21)

        state = RoomState(settled_room_c={"5.0": {"20.0": 20.6}})
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("step_down", 20))

    def test_strong_down_waits_for_evidence_before_a_followup_drop_near_floor(self):
        cfg = replace(CONFIG, step_c=1, grid_c=1, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        inp = replace(INPUT, temps=readings((10, 23.4), (0, 23.4)), setpoint_c=23)
        state = RoomState(hold_offset={"5.0": 0}, strong_at=minutes_ago(60))
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("floor_reserve", 23))

        state = replace(state, settled_room_c={"5.0": {"22.0": 22.05}})
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual((decision.reason, decision.setpoint_c), ("step_down", 22))

    def test_temperature_with_two_observations_stays_raw(self):
        self.assertEqual(
            time_weighted_temperature(readings((10, 22), (0, 21)), NOW, 600), 21
        )

    def test_trend_slope_and_none(self):
        temps = readings((0, 23.0), (20, 0.0), (10, 21.0), (8, 22.4), (-1, 30.0))
        self.assertAlmostEqual(trend_k_per_min(temps, NOW, 10.0), 23 / 140)
        self.assertIsNone(trend_k_per_min(temps, NOW, 5.0))
        self.assertIsNone(trend_k_per_min(readings((0, 22.0), (0, 23.0)), NOW, 10.0))

    def test_holds_when_on_target(self):
        decision, state = regulate(CONFIG, TARGET, INPUT, RoomState())
        self.assertEqual((decision.hvac, decision.setpoint_c), ("heat", 22.0))
        self.assertEqual((decision.fan_level, decision.reason), (1, "hold"))
        self.assertEqual(decision.predicted_c, 22.0)
        self.assertIsNone(state.last_step_at)

    def test_deadbands_apply_to_proportional_term_only(self):
        cfg = replace(CONFIG, confirm_evals=1, comfort_margin_k=0)
        for temp, hold, expected in (
            (21.9, 22.25, 22.0),
            (21.8, 22.25, 22.5),
            (22.3, 21.75, 22.0),
            (22.4, 21.75, 21.5),
            (21.95, 23.0, 22.5),
        ):
            with self.subTest(temp=temp, hold=hold):
                inp = replace(INPUT, temps=readings((0, temp)))
                decision, _ = regulate(
                    cfg, TARGET, inp, RoomState(hold_offset={"5.0": hold - 22.0})
                )
                self.assertEqual(decision.setpoint_c, expected)

    def test_small_over_one_half_step_down(self):
        inp = replace(INPUT, temps=readings((10, 23.0), (0, 23.0)))
        _, pending = regulate(CONFIG, TARGET, inp, RoomState())
        decision, state = regulate(CONFIG, TARGET, inp, pending)
        self.assertEqual((decision.hvac, decision.setpoint_c), ("heat", 21.5))
        self.assertEqual(decision.reason, "step_down")
        self.assertEqual(state.last_step_at, NOW)

    def test_step_confirmation_resets_on_hold_or_direction_change(self):
        warm = replace(INPUT, temps=readings((0, 23.0)))
        # A cold floor correction is needed even inside the deadband.
        cold = replace(INPUT, temps=readings((0, 21.75)))
        target = replace(TARGET, floor_c=22.0)
        first, state = regulate(
            CONFIG, target, warm, RoomState(hold_offset={"5.0": -0.5})
        )
        self.assertEqual(first.setpoint_c, 22.0)
        down, _ = regulate(CONFIG, target, warm, state)
        self.assertEqual(down.setpoint_c, 21.5)
        held, reset = regulate(CONFIG, target, INPUT, state)
        self.assertEqual(held.setpoint_c, 22.0)
        again, _ = regulate(CONFIG, target, warm, reset)
        self.assertEqual(again.setpoint_c, 22.0)
        reversed_step, state = regulate(CONFIG, target, cold, state)
        self.assertEqual(reversed_step.setpoint_c, 22.0)
        up, _ = regulate(CONFIG, target, cold, state)
        self.assertEqual(up.setpoint_c, 22.5)

    def test_cold_confirmation_survives_noise_and_periodic_ripple(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0)
        target = replace(TARGET, floor_c=TARGET.target_c)
        traces = {
            "noise": (
                21.9,
                21.9,
                21.8,
                21.9,
                21.8,
                21.9,
                21.9,
                21.8,
                21.8,
                21.9,
                21.8,
                21.9,
                21.9,
                21.9,
                21.8,
                21.9,
            ),
            "12 min ripple": tuple(
                round(21.851 + 0.07 * math.sin(minute * math.pi / 6), 1)
                for minute in range(16)
            ),
        }
        for label, temps in traces.items():
            with self.subTest(trace=label):
                samples = tuple(
                    (NOW + timedelta(minutes=i), temp - 0.1)
                    for i, temp in enumerate(temps)
                )
                first = replace(INPUT, now=samples[10][0], temps=samples[:11])
                second = replace(INPUT, now=samples[15][0], temps=samples)
                self.assertLess(trend_k_per_min(first.temps, first.now, 10), 0)
                self.assertGreater(trend_k_per_min(second.temps, second.now, 10), 0)
                initial, pending = regulate(cfg, target, first, RoomState())
                self.assertEqual(initial.setpoint_c, 22.0)
                confirmed, _ = regulate(cfg, target, second, pending)
                self.assertLess(confirmed.predicted_c, target.target_c)
                self.assertEqual(confirmed.setpoint_c, 23.0)

    def test_pi_hysteresis_uses_unrounded_desired(self):
        cfg = replace(CONFIG, grid_c=1.0, confirm_evals=1, comfort_margin_k=0)
        target = replace(TARGET, floor_c=20.0)
        for hold, current, expected in (
            (22.74, 22.0, 22.0),
            (22.75, 22.0, 23.0),
            (22.25, 23.0, 22.0),
            (22.26, 23.0, 23.0),
        ):
            with self.subTest(hold=hold, current=current):
                inp = replace(INPUT, setpoint_c=current, temps=readings((0, 21.99)))
                decision, _ = regulate(
                    cfg, target, inp, RoomState(hold_offset={"5.0": hold - 22.0})
                )
                self.assertEqual(decision.setpoint_c, expected)

    def test_pi_bands_limit_normal_rounded_setpoint(self):
        cfg = replace(CONFIG, grid_c=1.0, confirm_evals=1, kp=3.0)
        for temp, hold, current in ((21.6, 21.75, 22.0), (23.0, 22.25, 22.0)):
            with self.subTest(temp=temp):
                inp = replace(INPUT, temps=readings((0, temp)), setpoint_c=current)
                decision, _ = regulate(
                    cfg, TARGET, inp, RoomState(hold_offset={"5.0": hold - 22.0})
                )
                self.assertEqual(decision.setpoint_c, current)

    def test_falling_forecast_uses_at_least_forty_minutes(self):
        inp = replace(INPUT, temps=readings((10, 22.1), (0, 22.0)))
        for lookahead, expected in ((10, 21.6), (50, 21.5)):
            decision, _ = regulate(
                replace(CONFIG, lookahead_min=lookahead), TARGET, inp, RoomState()
            )
            self.assertAlmostEqual(decision.predicted_c, expected)

    def test_cold_confirmation_counts_when_prediction_temporarily_overshoots(self):
        target = replace(TARGET, floor_c=TARGET.target_c)
        rising = replace(INPUT, temps=readings((5, 21.55), (0, 21.8)))
        held, pending = regulate(CONFIG, target, rising, RoomState())
        self.assertGreater(held.predicted_c, target.target_c)
        self.assertEqual(held.setpoint_c, 22.0)
        now = NOW + timedelta(minutes=5)
        steady = replace(rising, now=now, temps=((NOW, 21.8), (now, 21.8)))
        step, _ = regulate(CONFIG, target, steady, pending)
        self.assertEqual(step.setpoint_c, 22.5)

    def test_rising_floor_can_send_one_step_before_the_cold_trigger(self):
        night = replace(TARGET, target_c=20.5, floor_c=20.5)
        morning = replace(TARGET, target_c=21, floor_c=21)
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0)
        initial = replace(INPUT, temps=readings((0, 21.05)), setpoint_c=22)
        _, state = regulate(cfg, night, initial, RoomState())
        now = NOW + timedelta(minutes=5)
        inp = replace(initial, now=now, temps=((now, 21.05),))
        first, state = regulate(cfg, morning, inp, state)
        self.assertEqual(
            (first.reason, first.setpoint_c, first.cold_reason),
            ("rising_floor", 23, None),
        )
        later = now + timedelta(minutes=5)
        next_input = replace(inp, now=later, temps=((later, 21.05),), setpoint_c=23)
        held, state = regulate(cfg, morning, next_input, state)
        self.assertEqual(held.setpoint_c, 23)
        self.assertIsNone(state.floor_raised_at)

    def test_second_cold_step_requires_both_the_wait_and_a_non_rising_room(self):
        cfg = replace(CONFIG, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        cold = replace(INPUT, temps=readings((0, 21.8)))
        first, state = regulate(cfg, target, cold, RoomState())
        self.assertEqual(first.setpoint_c, 22.5)
        for minutes, old, temp, expected in (
            (5, 21.8, 21.55, 22.5),
            (20, 21.63, 21.8, 22.5),
            (20, 21.8, 21.75, 23),
        ):
            with self.subTest(minutes=minutes, old=old, temp=temp):
                now = NOW + timedelta(minutes=minutes)
                inp = replace(
                    cold,
                    now=now,
                    temps=((now - timedelta(minutes=10), old), (now, temp)),
                    setpoint_c=22.5,
                )
                decision, _ = regulate(cfg, target, inp, state)
                self.assertEqual(decision.setpoint_c, expected)
        now = NOW + timedelta(minutes=20)
        inp = replace(cold, now=now, temps=((now, 21.75),), setpoint_c=22.5)
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual(decision.reason, "cold_response_pending")

    def test_cold_hysteresis_uses_the_median_and_strict_threshold(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        inp = replace(INPUT, setpoint_c=24.0)
        for temps, expected in (
            (readings((11, 21.6)), None),
            (readings((10, 22.0), (5, 22.0), (0, 21.6)), None),
            (readings((10, 21.9), (5, 21.9), (0, 21.8)), None),
            (readings((10, 21.8), (5, 21.8), (0, 22.0)), "cold_step"),
        ):
            with self.subTest(temps=temps):
                decision, _ = regulate(
                    cfg, target, replace(inp, temps=temps), RoomState()
                )
                self.assertEqual(decision.cold_reason, expected)

    def test_marginal_forecast_uses_regular_confirmation_and_dead_time(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        target = replace(TARGET, floor_c=22.0)
        inp = replace(
            INPUT, temps=readings((10, 22.0), (5, 22.0), (0, 21.9)), setpoint_c=24
        )
        state = RoomState(hold_offset={"5.0": 1.0}, last_step_at=minutes_ago(5))
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual(
            (decision.setpoint_c, decision.reason), (24, "response_pending")
        )
        state = replace(state, last_step_at=minutes_ago(20))
        decision, pending = regulate(cfg, target, inp, state)
        self.assertEqual((decision.setpoint_c, decision.reason), (24, "confirm_step"))
        decision, updated = regulate(cfg, target, inp, pending)
        self.assertEqual((decision.setpoint_c, decision.reason), (25, "step_up"))
        self.assertIsNone(decision.cold_reason)

    def test_cold_cap_and_bounded_deep_recovery(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(hold_offset={"5.0": 1.0})
        for current, temp, expected in (
            (25, 21.8, 25),
            (25, 21.5, 26),
            (20, 21.5, 22),
            (24, 21.5, 25),
            (20, 21.6, 21),
        ):
            with self.subTest(current=current, temp=temp):
                inp = replace(INPUT, setpoint_c=current, temps=readings((0, temp)))
                decision, _ = regulate(cfg, target, inp, state)
                self.assertEqual(decision.setpoint_c, expected)
        for elapsed, expected in ((20, 21), (30, 22)):
            with self.subTest(elapsed=elapsed):
                prior = replace(
                    state,
                    last_step_at=minutes_ago(elapsed),
                    last_cold_at=minutes_ago(elapsed),
                )
                inp = replace(
                    INPUT, setpoint_c=20, temps=readings((10, 21.4), (0, 21.4))
                )
                decision, _ = regulate(cfg, target, inp, prior)
                self.assertEqual(decision.setpoint_c, expected)

    def test_mild_cold_catch_up_waits_at_cap_without_learning(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        for elapsed, old, measured, current, expected in (
            (19, 21.7, 21.7, 24, 24),
            (20, 21.6, 21.7, 24, 24),
            (20, 22.05, 22.05, 24, 24),
            (20, 21.7, 21.7, 24, 25),
            (20, 21.8, 21.7, 25, 26),
            (20, 21.7, 21.7, 26, 26),
        ):
            with self.subTest(
                elapsed=elapsed, old=old, measured=measured, current=current
            ):
                last_step = minutes_ago(elapsed)
                state = RoomState(
                    hold_offset={"5.0": 0.0},
                    last_step_at=last_step,
                    last_cold_at=last_step,
                )
                inp = replace(
                    INPUT, temps=readings((10, old), (0, measured)), setpoint_c=current
                )
                decision, updated = regulate(cfg, target, inp, state)
                self.assertEqual(decision.setpoint_c, expected)
                self.assertEqual(
                    decision.cold_reason, "cold_step" if expected > current else None
                )
                self.assertEqual(updated.hold_offset, state.hold_offset)

    def test_slow_deep_cold_recovery_allows_one_step_while_rising(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(
            hold_offset={"5.0": 1.0},
            last_step_at=minutes_ago(30),
            last_cold_at=minutes_ago(30),
        )
        inp = replace(INPUT, setpoint_c=22.0, temps=readings((15, 20.7), (0, 21.0)))
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual(
            (decision.setpoint_c, decision.cold_reason), (23.0, "cold_step")
        )

    def test_deep_cold_recovery_holds_if_the_rise_projects_to_the_floor(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(
            hold_offset={"5.0": 1.0},
            last_step_at=minutes_ago(30),
            last_cold_at=minutes_ago(30),
        )
        inp = replace(INPUT, setpoint_c=22.0, temps=readings((15, 20.6), (0, 21.3)))
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual(
            (decision.setpoint_c, decision.reason), (22.0, "cold_response_pending")
        )

    def test_rising_room_during_setback_recovery_cannot_exceed_cold_cap(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(
            hold_offset={"5.0": 1.25},
            last_floor_rise_at=minutes_ago(40),
            last_floor_c=22.0,
            last_step_at=minutes_ago(25),
            last_cold_at=minutes_ago(25),
            last_integrated_at=minutes_ago(5),
            pending_direction="up",
            pending_count=cfg.confirm_evals,
        )
        inp = replace(
            INPUT,
            temps=readings(*((age, 21.6 - age / 100) for age in range(15, -1, -1))),
            setpoint_c=25,
            learning_allowed=True,
        )
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual(
            (decision.setpoint_c, decision.reason), (25, "cold_response_pending")
        )

    def test_min_step_interval_respected(self):
        cfg = replace(CONFIG, dead_time_min=0)
        for temp, expected in ((23.0, 21.5), (21.2, 22.5)):
            with self.subTest(temp=temp):
                inp = replace(INPUT, temps=readings((10, temp), (0, temp)))
                _, state = regulate(
                    cfg, TARGET, inp, RoomState(last_step_at=minutes_ago(4))
                )
                decision, updated = regulate(cfg, TARGET, inp, state)
                self.assertEqual(
                    (decision.setpoint_c, decision.reason), (22.0, "min_interval")
                )
                self.assertEqual(updated.last_step_at, state.last_step_at)

                state = replace(state, last_step_at=minutes_ago(5))
                decision, updated = regulate(cfg, TARGET, inp, state)
                self.assertEqual(decision.setpoint_c, expected)
                self.assertEqual(updated.last_step_at, NOW)

    def test_fast_rise_strong_step_user_example(self):
        inp = replace(INPUT, temps=readings((10, 23.0), (0, 25.0)), setpoint_c=21.5)
        state = RoomState(hold_offset={"5.0": 4.0}, last_step_at=minutes_ago(1))
        decision, updated = regulate(CONFIG, TARGET, inp, state)
        self.assertEqual(decision.hvac, "heat")
        self.assertGreaterEqual(inp.setpoint_c - decision.setpoint_c, 1.0)
        self.assertLessEqual(inp.setpoint_c - decision.setpoint_c, 2.0)
        self.assertEqual(decision.predicted_c, 27.0)
        self.assertEqual(decision.reason, "strong_down")
        self.assertEqual(updated.last_step_at, NOW)

    def test_strong_step_needs_real_overheating_and_positive_long_trend(self):
        for temps in (
            readings((10, 21.0), (0, 23.4)),  # Prediction exceeds 1.5 K, room does not.
            readings((15, 26.0), (10, 23.0), (0, 24.0)),  # Only short trend rises.
            readings((10, 22.6), (5, 22.7), (0, 24.0)),  # Isolated warm-air spike.
            readings(
                (15, 22.0), (10, 24.5), (0, 23.75)
            ),  # Long trend rises, prediction is below threshold.
        ):
            with self.subTest(temps=temps):
                decision, _ = regulate(
                    CONFIG, TARGET, replace(INPUT, temps=temps), RoomState()
                )
                self.assertNotEqual(decision.reason, "strong_down")
                self.assertIn(decision.setpoint_c, (22.0, 22.0 - CONFIG.grid_c))
        inp = replace(INPUT, temps=readings((15, 23.2), (10, 23.4), (0, 24.0)))
        decision, _ = regulate(CONFIG, TARGET, inp, RoomState())
        self.assertEqual((decision.setpoint_c, decision.reason), (20.0, "strong_down"))

    def test_upward_step_waits_15_minutes_after_strong_down(self):
        rising = replace(INPUT, temps=readings((10, 23.0), (0, 25.0)))
        down, state = regulate(CONFIG, TARGET, rising, RoomState())
        self.assertEqual(down.reason, "strong_down")
        self.assertEqual(state.to_json().get("strong_at"), NOW.isoformat())
        state = RoomState.from_json(json.loads(json.dumps(state.to_json())))

        for minutes in (10, 14, 15):
            now = NOW + timedelta(minutes=minutes)
            inp = replace(
                INPUT, now=now, temps=((now, 21.25),), setpoint_c=down.setpoint_c
            )
            decision, state = regulate(CONFIG, TARGET, inp, state)
            if minutes < 15:
                self.assertEqual(
                    (decision.setpoint_c, decision.reason), (20.0, "after_strong")
                )
            else:
                self.assertEqual(decision.setpoint_c, 20.5)

    def test_whole_degree_grid_steps_and_clamp_recovery(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, confirm_evals=1)
        for temp, current, clamp, expected in (
            (23.25, 25.0, (16.0, 30.0), 24.0),
            (21.2, 22.0, (16.0, 30.0), 23.0),
            (22.0, 25.5, (19.8, 24.5), 24.0),
            (22.0, 19.5, (19.8, 24.5), 20.0),
            (22.0, None, (19.8, 24.5), 22.0),
        ):
            with self.subTest(temp=temp, current=current, clamp=clamp):
                inp = replace(
                    INPUT, temps=readings((0, temp)), setpoint_c=current, clamp=clamp
                )
                original = (
                    RoomState(hold_offset={"5.0": 2.4})
                    if temp == 23.25
                    else RoomState()
                )
                decision, _ = regulate(cfg, TARGET, inp, original)
                self.assertEqual(decision.setpoint_c, expected)

        recent = RoomState(last_step_at=minutes_ago(4))
        inp = replace(INPUT, setpoint_c=26.5)
        decision, _ = regulate(cfg, TARGET, inp, recent)
        self.assertEqual((decision.setpoint_c, decision.reason), (None, "min_interval"))
        inp = replace(INPUT, setpoint_c=22.5, temps=readings((31, 22.0)))
        decision, _ = regulate(cfg, TARGET, inp, RoomState())
        self.assertEqual((decision.setpoint_c, decision.reason), (None, "stale_sensor"))

    def test_whole_degree_grid_strong_step_on_23_to_25_rise(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0)
        inp = replace(INPUT, temps=readings((10, 23.0), (0, 25.0)), setpoint_c=21.0)
        state = RoomState(last_step_at=minutes_ago(1))
        decision, updated = regulate(cfg, TARGET, inp, state)
        self.assertEqual((decision.hvac, decision.setpoint_c), ("heat", 19.0))
        self.assertEqual((decision.predicted_c, decision.reason), (27.0, "strong_down"))
        self.assertEqual(updated.last_step_at, NOW)

    def test_strong_down_waits_for_the_previous_strong_response(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0)
        inp = replace(INPUT, temps=readings((10, 23.0), (0, 25.0)), setpoint_c=24.0)
        first, state = regulate(cfg, TARGET, inp, RoomState())
        self.assertEqual((first.reason, first.setpoint_c), ("strong_down", 22.0))

        for elapsed, expected in ((5, 22.0), (15, 20.0)):
            with self.subTest(elapsed=elapsed):
                now = NOW + timedelta(minutes=elapsed)
                later = replace(
                    inp,
                    now=now,
                    temps=((now - timedelta(minutes=10), 24.0), (now, 25.0)),
                    setpoint_c=first.setpoint_c,
                )
                decision, _ = regulate(cfg, TARGET, later, state)
                self.assertEqual(decision.setpoint_c, expected)

    def test_eg_warm_air_pulse_does_not_stack_a_strong_reduction(self):
        cfg = replace(CONFIG, step_c=1.0, grid_c=1.0, strong_warm_anchor=True)
        target = replace(TARGET, floor_c=22.0)
        inp = replace(INPUT, temps=readings((13, 22.3), (9.1, 23.5), (0.4, 23.9)))
        state = RoomState(last_step_at=minutes_ago(5))
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual(decision.setpoint_c, 22.0)

        warm = replace(
            inp, temps=readings((15, 23.5), (10, 23.6), (5, 24.0), (0, 24.1))
        )
        decision, _ = regulate(cfg, target, warm, state)
        self.assertEqual((decision.setpoint_c, decision.reason), (20.0, "strong_down"))

    def test_two_minute_warm_pulse_does_not_trigger_strong_reduction(self):
        temps = readings((10, 23.2), (5, 23.2), (2, 23.7), (1, 23.7), (0, 23.7))
        control = time_weighted_temperature(temps, NOW, CONFIG.observation_window_s)
        self.assertAlmostEqual(control, 23.3)
        inp = replace(INPUT, temps=temps, setpoint_c=24.0, control_temp_c=control)
        state = RoomState(last_step_at=minutes_ago(1))
        decision, _ = regulate(CONFIG, TARGET, inp, state)
        self.assertNotEqual(decision.reason, "strong_down")
        self.assertEqual(decision.setpoint_c, 24.0)

    def test_confirmation_retains_translated_tenths(self):
        cfg = replace(CONFIG, grid_c=0.1, step_c=0.1)
        inp = replace(
            INPUT,
            clamp=(0, 14),
            setpoint_c=21.3 - 16,
            temps=readings((10.1, 5), (0.1, 5)),
        )
        decision, _ = regulate(
            cfg, RoomTarget(5, 4, "heat", "fixed:1"), inp, RoomState()
        )
        self.assertEqual(decision.setpoint_c, inp.setpoint_c)

    def test_hot_off_grid_setpoint_rounds_clamp_minimum_up(self):
        inp = replace(
            INPUT, temps=readings((0.2, 24)), setpoint_c=19.9, clamp=(19.8, 26)
        )
        decision, _ = regulate(CONFIG, TARGET, inp, RoomState())
        self.assertEqual(
            (decision.hvac, decision.setpoint_c, decision.reason),
            ("heat", 20, "hold_far_above"),
        )

    def test_hold_far_above_at_clamp(self):
        for clamp, lower in (
            ((16.0, 30.0), 19.0),
            ((20.0, 26.0), 20.0),
            ((19.8, 26.0), 20.0),
        ):
            for room_temp, setpoint, hvac in (
                (24.0, lower, "heat"),
                (24.0, lower + 0.5, "heat"),
                (23.5, lower, "heat"),
            ):
                with self.subTest(clamp=clamp, room_temp=room_temp, setpoint=setpoint):
                    inp = replace(
                        INPUT,
                        temps=readings((0, room_temp)),
                        setpoint_c=setpoint,
                        clamp=clamp,
                    )
                    decision, _ = regulate(CONFIG, TARGET, inp, RoomState())
                    self.assertEqual(decision.hvac, hvac)
                    if room_temp == 24 and setpoint == lower:
                        self.assertEqual(decision.setpoint_c, lower)
                        self.assertEqual(decision.reason, "hold_far_above")

    def test_on_again_below_target(self):
        inp = replace(INPUT, heating=False, temps=readings((0, 22.0)))
        decision, _ = regulate(CONFIG, TARGET, inp, RoomState())
        self.assertEqual(decision.hvac, "off")

        inp = replace(inp, temps=readings((0, 21.9)))
        decision, _ = regulate(CONFIG, TARGET, inp, RoomState())
        self.assertEqual((decision.hvac, decision.reason), ("heat", "on_below_target"))

    def test_cold_boost_stage2_and_limits(self):
        inp = replace(INPUT, temps=readings((10, 20.75), (0, 20.75)))
        _, pending = regulate(CONFIG, TARGET, inp, RoomState())
        decision, boosted = regulate(CONFIG, TARGET, inp, pending)
        self.assertEqual((decision.setpoint_c, decision.fan_level), (23.0, 2))
        self.assertEqual(boosted.boost_since, NOW)

        for limit in (dict(max_fan_level=1), dict(fan_levels=1)):
            with self.subTest(limit=limit):
                decision, state = regulate(
                    CONFIG, TARGET, replace(inp, **limit), boosted
                )
                self.assertEqual(decision.fan_level, 1)
                self.assertIsNone(state.boost_since)

        recovered = replace(INPUT, temps=readings((0, 21.8)))
        decision, state = regulate(CONFIG, TARGET, recovered, boosted)
        self.assertEqual(decision.fan_level, 1)
        self.assertEqual(state.boost_ended_at, NOW)

        near_target = replace(INPUT, temps=readings((0, 21.8)))
        near_floor = replace(TARGET, floor_c=22.0)
        _, pending = regulate(CONFIG, near_floor, near_target, RoomState())
        decision, _ = regulate(CONFIG, near_floor, near_target, pending)
        self.assertEqual((decision.setpoint_c, decision.fan_level), (22.5, 1))

        decision, state = regulate(
            CONFIG, TARGET, inp, replace(boosted, boost_since=minutes_ago(30))
        )
        self.assertEqual(decision.fan_level, 1)
        self.assertEqual(state.boost_ended_at, NOW)
        self.assertIsNone(state.boost_since)
        for ago, expected in ((29, 1), (30, 2)):
            with self.subTest(cooldown_elapsed_min=ago):
                cooldown = replace(state, boost_ended_at=minutes_ago(ago))
                decision, _ = regulate(CONFIG, TARGET, inp, cooldown)
                self.assertEqual(decision.fan_level, expected)

    def test_boost_starts_only_below_floor_minus_half_a_degree(self):
        for temp, fan in ((21.25, 1), (21.0, 1), (20.99, 2)):
            with self.subTest(temp=temp):
                inp = replace(INPUT, temps=readings((0, temp)))
                first, state = regulate(CONFIG, TARGET, inp, RoomState())
                second, _ = regulate(CONFIG, TARGET, inp, state)
                self.assertEqual((first.setpoint_c, first.fan_level), (22.0, fan))
                self.assertEqual(second.fan_level, fan)

    def test_fixed_fan_policy(self):
        target = replace(TARGET, fan_policy="fixed:4")
        inp = replace(INPUT, temps=readings((0, 20.0)))
        decision, state = regulate(CONFIG, target, inp, RoomState())
        self.assertEqual(decision.fan_level, 4)
        self.assertIsNone(state.boost_since)
        decision, _ = regulate(CONFIG, target, replace(inp, max_fan_level=2), state)
        self.assertEqual(decision.fan_level, 2)

    def test_invalid_fixed_fan_policy_falls_back_to_normal(self):
        inp = replace(INPUT, temps=readings((0, 20.0)), fan_levels=3)
        for policy in ("fixed:", "fixed:fast", "fixed:0", "fixed:-1", "fixed:4"):
            with self.subTest(policy=policy):
                target = replace(TARGET, fan_policy=policy)
                decision, state = regulate(CONFIG, target, inp, RoomState())
                self.assertEqual(decision.fan_level, 2)
                self.assertEqual(state.boost_since, NOW)

    def test_integrates_measured_error_over_elapsed_time_per_bucket(self):
        cfg = replace(CONFIG, ki_k_per_kh=0.5)
        inp = replace(
            INPUT,
            temps=readings((10, 20.0), (0, 21.5)),
            setpoint_c=23.0,
            learning_allowed=True,
        )
        original = RoomState(
            hold_offset={"0.0": -1.0},
            last_integrated_at=minutes_ago(12),
            last_step_at=minutes_ago(30),
        )
        decision, updated = regulate(cfg, TARGET, inp, original)
        self.assertGreater(decision.predicted_c, TARGET.target_c)
        self.assertAlmostEqual(updated.hold_offset["5.0"], -0.93)
        self.assertEqual(updated.hold_offset["0.0"], -1.0)
        self.assertEqual(updated.last_integrated_at, NOW)
        self.assertEqual(original.hold_offset, {"0.0": -1.0})

        now = NOW + timedelta(minutes=6)
        _, other = regulate(
            cfg,
            TARGET,
            replace(inp, now=now, outdoor_c=2.0, temps=((now, 23.0),)),
            replace(updated, last_step_at=original.last_step_at),
        )
        self.assertAlmostEqual(other.hold_offset["0.0"], -1.04)
        self.assertEqual(other.hold_offset["5.0"], updated.hold_offset["5.0"])

    def test_unseen_bucket_uses_nearest_hold_and_current_setpoint_as_fallback(self):
        inp = replace(INPUT, outdoor_c=-1, setpoint_c=24, learning_allowed=True)
        original = RoomState(hold_offset={"-10.0": 2.0, "5.0": 1.0})
        _, updated = regulate(CONFIG, TARGET, inp, original)
        self.assertEqual(updated.hold_offset["-5.0"], 2.0)
        _, missing = regulate(CONFIG, TARGET, replace(inp, outdoor_c=None), updated)
        self.assertEqual(missing.hold_offset["none"], 2.0)
        _, fallback = regulate(CONFIG, TARGET, inp, RoomState())
        self.assertEqual(fallback.hold_offset["-5.0"], 2.0)
        _, invalid = regulate(CONFIG, TARGET, replace(inp, setpoint_c=28), RoomState())
        self.assertEqual(invalid.hold_offset["-5.0"], 0.0)

    def test_target_change_moves_the_hold_without_relearning(self):
        target = replace(TARGET, target_c=20.5, floor_c=20.0)
        inp = replace(INPUT, setpoint_c=24.0, temps=readings((0, 21.25)))
        original = RoomState(hold_offset={"5.0": 1.5})
        cfg = replace(CONFIG, confirm_evals=1)
        decision, updated = regulate(cfg, target, inp, original)
        self.assertEqual(decision.setpoint_c, 23.5)
        self.assertEqual(updated.hold_offset, original.hold_offset)

    def test_integral_skips_the_pending_response_and_integrates_only_elapsed_tail(self):
        inp = replace(INPUT, temps=readings((0, 21.7)), learning_allowed=True)
        gain = CONFIG.ki_k_per_kh
        for elapsed, expected in ((5, 1.0), (15, 1.0), (20, 1.0 + gain * 0.5 * 5 / 60)):
            with self.subTest(elapsed=elapsed):
                original = RoomState(
                    hold_offset={"5.0": 1.0},
                    last_step_at=minutes_ago(elapsed),
                    last_integrated_at=minutes_ago(10),
                )
                _, updated = regulate(CONFIG, TARGET, inp, original)
                self.assertAlmostEqual(updated.hold_offset["5.0"], expected)

    def test_learning_is_symmetric(self):
        state = RoomState(hold_offset={"5.0": 1.0}, last_integrated_at=minutes_ago(20))
        comfort = TARGET.target_c + CONFIG.comfort_margin_k
        offsets = []
        for error in (0.6, -0.6):
            inp = replace(
                INPUT, temps=readings((0, comfort - error)), learning_allowed=True
            )
            _, updated = regulate(CONFIG, TARGET, inp, state)
            offsets.append(updated.hold_offset["5.0"] - state.hold_offset["5.0"])
        change = CONFIG.ki_k_per_kh * 0.6 * 20 / 60
        self.assertAlmostEqual(offsets[0], change)
        self.assertAlmostEqual(offsets[1], -change)

    def test_unlearns_while_floor_reserve_blocks_step(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(hold_offset={"5.0": 1.76}, last_integrated_at=NOW)
        setpoint = 24
        for minute in range(5, 121, 5):
            now = NOW + timedelta(minutes=minute)
            inp = replace(
                INPUT,
                now=now,
                temps=((now, 22.8),),
                setpoint_c=setpoint,
                learning_allowed=True,
            )
            decision, state = regulate(cfg, target, inp, state)
            if minute <= 45:
                self.assertEqual(
                    (decision.setpoint_c, decision.reason), (24, "floor_reserve")
                )
                self.assertLess(state.hold_offset["5.0"], 1.76)
            setpoint = decision.setpoint_c
        self.assertGreaterEqual(1.76 - state.hold_offset["5.0"] + 1e-12, 0.25)

    def test_no_upward_learning_during_setback_recovery(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        state = RoomState(
            hold_offset={"5.0": 0.6}, last_floor_c=20.5, last_integrated_at=NOW
        )
        setpoint = 22
        cold_steps = []
        for minute in range(5, 151, 5):
            floor = min(22.0, 21 + 0.5 * ((minute - 5) // 30))
            temp = floor - 0.4 if minute <= 75 else 22.15
            now = NOW + timedelta(minutes=minute)
            target = replace(TARGET, target_c=floor, floor_c=floor)
            inp = replace(
                INPUT,
                now=now,
                temps=((now, temp),),
                setpoint_c=setpoint,
                learning_allowed=True,
            )
            decision, state = regulate(cfg, target, inp, state)
            if decision.cold_reason:
                cold_steps.append(decision)
            setpoint = decision.setpoint_c
            self.assertLessEqual(state.hold_offset["5.0"], 0.65)
        self.assertTrue(cold_steps)
        self.assertEqual(state.last_floor_rise_at, NOW + timedelta(minutes=65))
        self.assertIsNone(state.floor_raised_at)

    def test_persistent_overshoot_steps_down(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState(
            hold_offset={"-5.0": 0.59, "0.0": 0.63, "5.0": 1.76},
            last_integrated_at=NOW,
            settled_room_c={"5.0": {"23.0": 22.55}},
        )
        for minute in range(5, 76, 5):
            now = NOW + timedelta(minutes=minute)
            temp = 22.85 + (0.05 if minute % 10 else -0.05)
            inp = replace(
                INPUT,
                now=now,
                temps=((now, temp),),
                outdoor_c=8,
                setpoint_c=24,
                learning_allowed=True,
            )
            decision, state = regulate(cfg, target, inp, state)
            if decision.setpoint_c != 24:
                self.assertEqual(
                    (decision.setpoint_c, decision.reason), (23, "step_down")
                )
                self.assertEqual(state.overshoot_km, 0.0)
                break
        else:
            self.fail("continued heating at setpoint 24 beyond 75 minutes")

    def test_budget_requires_safe_lower_setpoint_observation(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        inp = replace(INPUT, temps=readings((0, 22.85)), setpoint_c=24)
        for observed in ({}, {"0.0": {"23.0": 22.55}}, {"5.0": {"23.0": 21.9}}):
            with self.subTest(observed=observed):
                state = RoomState(
                    hold_offset={"5.0": 1.76}, overshoot_km=50, settled_room_c=observed
                )
                decision, updated = regulate(cfg, target, inp, state)
                self.assertEqual(decision.setpoint_c, 24)
                self.assertEqual(updated.overshoot_km, 50)

    def test_settled_evidence_requires_a_steady_hour_after_a_known_step(self):
        state = RoomState(
            last_step_at=minutes_ago(180),
            last_overshoot_at=minutes_ago(5),
        )
        inp = replace(INPUT, setpoint_c=23, learning_allowed=True)
        steady = readings((60, 22.6), (30, 22.6), (10, 22.6), (0, 22.6))
        drifting = readings((60, 22.85), (30, 22.73), (10, 22.6), (0, 22.6))
        for label, temps, prior, expected in (
            ("steady", steady, state, {"5.0": {"23.0": 22.6}}),
            ("drift", drifting, state, {}),
            ("short history", steady[1:], state, {}),
            ("unknown step", steady, replace(state, last_step_at=None), {}),
            ("premature", steady, replace(state, last_step_at=minutes_ago(179)), {}),
            (
                "recovery",
                steady,
                replace(state, last_floor_rise_at=minutes_ago(89)),
                {},
            ),
        ):
            with self.subTest(case=label):
                _, updated = regulate(CONFIG, TARGET, replace(inp, temps=temps), prior)
                self.assertEqual(updated.settled_room_c, expected)
        self.assertEqual(state.settled_room_c, {})

    def test_overshoot_budget_is_capped_even_while_the_floor_reserve_blocks(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        target = replace(TARGET, floor_c=22.0)
        inp = replace(INPUT, setpoint_c=24, temps=readings((0, 22.85)))
        state = RoomState(
            overshoot_km=59.0,
            last_overshoot_at=minutes_ago(5),
        )
        decision, updated = regulate(cfg, target, inp, state)
        self.assertEqual(decision.setpoint_c, 24)
        self.assertEqual(updated.overshoot_km, 60.0)

    def test_setback_does_not_reduce_beyond_one_grid_below_floor_without_evidence(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0, confirm_evals=1)
        target = replace(TARGET, target_c=20.5, floor_c=20.5)
        inp = replace(INPUT, setpoint_c=20, temps=readings((0, 21.75)))
        state = RoomState(hold_offset={"5.0": -2.0}, overshoot_km=60.0)
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual((decision.setpoint_c, decision.reason), (20, "floor_reserve"))
        state = replace(state, settled_room_c={"5.0": {"19.0": 20.85}})
        decision, _ = regulate(cfg, target, inp, state)
        self.assertEqual((decision.setpoint_c, decision.reason), (19, "step_down"))

    def test_short_heatup_overshoot_is_tolerated(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState.from_json(
            {
                "hold_offset": {"5.0": 1.75},
                "last_floor_rise_at": NOW.isoformat(),
                "last_integrated_at": NOW.isoformat(),
            }
        )
        for minute, temp in (
            (0, 22.2),
            (5, 23),
            (10, 23),
            (15, 23),
            (20, 23),
            (25, 22.2),
        ):
            now = NOW + timedelta(minutes=minute)
            inp = replace(
                INPUT,
                now=now,
                temps=((now, temp),),
                setpoint_c=24,
            )
            decision, state = regulate(cfg, target, inp, state)
            self.assertEqual(decision.setpoint_c, 24)
            self.assertAlmostEqual(
                state.to_json().get("overshoot_km"), max(0, temp - 22.2) * minute
            )

    def test_reserve_still_protects_floor(self):
        cfg = replace(CONFIG, grid_c=1.0, step_c=1.0, confirm_evals=1)
        target = replace(TARGET, floor_c=22.0)
        state = RoomState.from_json({"hold_offset": {"5.0": 1.0}, "overshoot_km": 50.0})
        inp = replace(INPUT, temps=readings((0, 22.2)), setpoint_c=24)
        decision, updated = regulate(cfg, target, inp, state)
        self.assertEqual((decision.setpoint_c, decision.reason), (24, "floor_reserve"))
        self.assertEqual(updated.to_json().get("overshoot_km"), 0.0)
        falling = replace(inp, temps=readings((10, 23.2), (0, 22.8)))
        state = replace(state, hold_offset={"5.0": 0.0})
        decision, updated = regulate(cfg, target, falling, state)
        self.assertEqual((decision.setpoint_c, decision.reason), (24, "floor_reserve"))
        self.assertEqual(updated.overshoot_km, 50.0)

    def test_integral_limits_and_anti_windup_at_device_clamps(self):
        cfg = replace(CONFIG, ki_k_per_kh=0.5)
        for temp, setpoint, hold, expected in (
            (21.0, 24.0, 25.75, 25.75),  # At the grid-aligned high clamp.
            (21.0, 23.0, 25.9, 26.0),  # Integral clamps at target + 4 K.
            (23.0, 20.0, 19.25, 19.25),  # At the grid-aligned low clamp.
            (23.0, 21.0, 19.1, 19.0),  # Integral clamps at target - 3 K.
            (23.0, 24.0, 23.0, 22.8),  # A warm room can unwind at the high clamp.
        ):
            with self.subTest(temp=temp, setpoint=setpoint, hold=hold):
                inp = replace(
                    INPUT,
                    temps=readings((0, temp)),
                    setpoint_c=setpoint,
                    clamp=(19.8, 24.2),
                    learning_allowed=True,
                )
                original = RoomState(
                    hold_offset={"5.0": hold - 22.0}, last_integrated_at=minutes_ago(30)
                )
                _, updated = regulate(cfg, TARGET, inp, original)
                self.assertAlmostEqual(updated.hold_offset["5.0"], expected - 22.0)

    def test_integral_restarts_after_invalid_evaluation(self):
        inp = replace(INPUT, temps=readings((0, 21.9)), learning_allowed=True)
        original = RoomState(
            hold_offset={"5.0": 1.0}, last_integrated_at=minutes_ago(5)
        )
        for inactive in (
            replace(inp, learning_allowed=False),
            replace(inp, heating=False),
            replace(inp, setpoint_c=None),
            replace(inp, temps=readings((31, 21.9))),
        ):
            with self.subTest(inactive=inactive):
                _, paused = regulate(CONFIG, TARGET, inactive, original)
                self.assertIsNone(paused.last_integrated_at)
                self.assertEqual(paused.hold_offset, original.hold_offset)
                _, resumed = regulate(CONFIG, TARGET, inp, paused)
                self.assertEqual(resumed.hold_offset, original.hold_offset)
                self.assertEqual(resumed.last_integrated_at, NOW)
        for elapsed in (0, -5, CONFIG.stale_after_min + 1):
            with self.subTest(elapsed=elapsed):
                previous = replace(original, last_integrated_at=minutes_ago(elapsed))
                _, updated = regulate(CONFIG, TARGET, inp, previous)
                self.assertEqual(updated.hold_offset, original.hold_offset)

    def test_cold_episode_does_not_raise_hold_even_after_the_cold_step_has_settled(
        self,
    ):
        cfg = replace(CONFIG, confirm_evals=1)
        cold = replace(INPUT, temps=readings((0, 21.0)), learning_allowed=True)
        decision, proposed = regulate(
            cfg,
            TARGET,
            cold,
            RoomState(
                hold_offset={"5.0": -1.0}, settled_room_c={"5.0": {"22.0": 21.75}}
            ),
        )
        self.assertEqual(
            (decision.setpoint_c, decision.cold_reason), (22.5, "cold_step")
        )
        self.assertEqual(proposed.hold_offset, {"5.0": -1.0})

        state = proposed
        setpoint = decision.setpoint_c
        samples = list(cold.temps)
        for minute in range(5, 50, 5):
            now = NOW + timedelta(minutes=minute)
            samples.append((now, 21.0))
            inp = replace(cold, now=now, temps=tuple(samples), setpoint_c=setpoint)
            decision, state = regulate(cfg, TARGET, inp, state)
            self.assertEqual(state.hold_offset, proposed.hold_offset)
            setpoint = decision.setpoint_c
        self.assertEqual(state.cold_base_setpoint_c, cold.setpoint_c)
        now += timedelta(minutes=5)
        inp = replace(
            cold, now=now, temps=(*samples, (now, 22.25)), setpoint_c=setpoint
        )
        decision, state = regulate(cfg, TARGET, inp, state)
        self.assertEqual(decision.reason, "cold_unwind")
        self.assertEqual(state.hold_offset, proposed.hold_offset)

        now += timedelta(minutes=20)
        inp = replace(
            inp,
            now=now,
            temps=((now, 21.8),),
            outdoor_c=2.0,
            setpoint_c=decision.setpoint_c,
        )
        _, state = regulate(cfg, TARGET, inp, state)
        self.assertEqual(state.hold_offset["5.0"], proposed.hold_offset["5.0"])
        self.assertGreater(state.hold_offset["0.0"], proposed.hold_offset["5.0"])

    def test_stale_sensor_holds(self):
        for cfg, temps in (
            (CONFIG, readings((31, 25.0))),
            (replace(CONFIG, stale_after_min=10.0), readings((11, 25.0))),
            (CONFIG, ()),
        ):
            with self.subTest(cfg=cfg, temps=temps):
                inp = replace(
                    INPUT, temps=temps, setpoint_c=19.0, learning_allowed=True
                )
                decision, state = regulate(cfg, TARGET, inp, RoomState())
                self.assertEqual((decision.hvac, decision.setpoint_c), ("heat", 19.0))
                self.assertEqual(decision.reason, "stale_sensor")
                self.assertIsNone(decision.predicted_c)
                self.assertEqual(state, RoomState())
        fresh = replace(INPUT, temps=readings((30, 25.0)), setpoint_c=19.0)
        decision, _ = regulate(CONFIG, TARGET, fresh, RoomState())
        self.assertEqual(decision.reason, "hold_far_above")

    def test_stale_sensor_respects_off_target(self):
        inp = replace(INPUT, temps=readings((31, 25.0)))
        decision, _ = regulate(CONFIG, replace(TARGET, hvac="off"), inp, RoomState())
        self.assertEqual((decision.hvac, decision.reason), ("off", "stale_sensor"))

    def test_eg_damping_ignores_slope(self):
        target = replace(TARGET, floor_c=20.5)
        inp = replace(
            INPUT,
            temps=readings((10, 21.0), (0, 22.0)),
            damp_until=NOW + timedelta(minutes=1),
        )
        decision, _ = regulate(CONFIG, target, inp, RoomState())
        self.assertEqual((decision.predicted_c, decision.setpoint_c), (22.0, 22.0))

        inp = replace(inp, damp_until=NOW)
        _, pending = regulate(CONFIG, target, inp, RoomState())
        decision, _ = regulate(CONFIG, target, inp, pending)
        self.assertEqual((decision.predicted_c, decision.setpoint_c), (23.0, 21.5))

    def test_half_degree_grid_and_clamp(self):
        for setpoint, clamp, temp, step, expected in (
            (23.0, (16.0, 30.0), 22.6, 0.5, 22.5),
            (25.5, (16.0, 30.0), 20.0, 0.5, 26.0),
            (24.0, (18.0, 24.2), 20.0, 0.5, 24.0),
            (20.0, (19.8, 25.0), 24.5, 0.5, 20.0),
            (22.0, (16.0, 30.0), 23.0, 0.3, 21.5),
            (22.2, (16.0, 30.0), 23.0, 0.5, 22.0),
            (26.5, (16.0, 30.0), 22.0, 0.5, 26.0),
            (30.0, (16.0, 30.0), 22.0, 0.5, 26.0),
            (18.0, (16.0, 30.0), 22.0, 0.5, 19.0),
            (None, (16.0, 30.0), 22.0, 0.5, 22.0),
        ):
            with self.subTest(setpoint=setpoint, clamp=clamp, temp=temp, step=step):
                inp = replace(
                    INPUT, setpoint_c=setpoint, clamp=clamp, temps=readings((0, temp))
                )
                decision, _ = regulate(
                    replace(CONFIG, step_c=step, confirm_evals=1),
                    TARGET,
                    inp,
                    RoomState(),
                )
                self.assertEqual(decision.setpoint_c, expected)

    def test_out_of_range_recovery_respects_interval_on_normal_and_cold_paths(self):
        for temp in (22.0, 21.0):
            for current, bound in ((30.0, 26.0), (18.0, 19.0)):
                with self.subTest(temp=temp, current=current):
                    inp = replace(INPUT, setpoint_c=current, temps=readings((0, temp)))
                    recent = RoomState(last_step_at=minutes_ago(4))
                    decision, state = regulate(CONFIG, TARGET, inp, recent)
                    self.assertEqual(
                        (decision.setpoint_c, decision.reason),
                        (current, "min_interval"),
                    )
                    self.assertEqual(state.last_step_at, recent.last_step_at)

                    decision, state = regulate(
                        CONFIG, TARGET, inp, RoomState(last_step_at=minutes_ago(5))
                    )
                    self.assertEqual(decision.setpoint_c, bound)
                    self.assertEqual(state.last_step_at, NOW)

    def test_state_json_roundtrip(self):
        state = RoomState(
            hold_offset={"5.0": 21.7 - 22.0, "none": 0.0},
            last_outdoor_bucket_c=5.0,
            last_cold_at=minutes_ago(3),
            last_step_at=NOW,
            boost_since=minutes_ago(10),
            boost_ended_at=minutes_ago(90),
            last_integrated_at=NOW,
            cold_base_setpoint_c=22.0,
            strong_at=minutes_ago(5),
            pending_direction="up",
            pending_count=1,
        )
        for original in (state, RoomState()):
            with self.subTest(original=original):
                restored = RoomState.from_json(
                    json.loads(json.dumps(original.to_json()))
                )
                self.assertEqual(restored, original)
        self.assertEqual(RoomState.from_json({}), RoomState())
        legacy = state.to_json()
        for key in (
            "strong_at",
            "pending_direction",
            "pending_count",
            "last_integrated_at",
            "cold_base_setpoint_c",
        ):
            legacy.pop(key)
        legacy.pop("hold_offset")
        legacy["hold"] = {"5.0": 21.7, "none": 22.0}
        legacy["last_learn_at"] = {"5.0": minutes_ago(60).isoformat()}
        legacy["last_cold_temp_c"] = 21.8
        legacy["pending_cold_setpoint_c"] = 22.5
        self.assertEqual(
            RoomState.from_json(legacy),
            replace(
                state,
                strong_at=None,
                pending_direction=None,
                pending_count=0,
                last_integrated_at=None,
                cold_base_setpoint_c=None,
            ),
        )

    def test_ratchet_state_json_roundtrip_and_old_state_defaults(self):
        old = {"hold_offset": {"5.0": 1.76}}
        raw = {
            **old,
            "last_floor_rise_at": minutes_ago(20).isoformat(),
            "overshoot_km": 14.0,
            "last_overshoot_at": NOW.isoformat(),
            "settled_room_c": {"5.0": {"23.0": 22.55}},
        }
        state = RoomState.from_json(json.loads(json.dumps(raw)))
        self.assertEqual(RoomState.from_json(state.to_json()), state)
        for key, value in raw.items():
            self.assertEqual(state.to_json()[key], value)
        self.assertEqual(state.last_floor_rise_at, minutes_ago(20))
        old_state = RoomState.from_json(old)
        self.assertEqual(old_state.hold_offset, old["hold_offset"])
        self.assertIsNone(old_state.last_floor_rise_at)
        self.assertEqual(old_state.overshoot_km, 0.0)
        self.assertIsNone(old_state.last_overshoot_at)
        self.assertEqual(old_state.settled_room_c, {})
