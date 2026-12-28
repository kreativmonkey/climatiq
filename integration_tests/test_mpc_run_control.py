"""The MPC plans one heating head with its learned waiting and running model."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
import random
from types import SimpleNamespace

import pytest

from custom_components.climatiq.core import run_response as rr
from custom_components.climatiq.mpc import PredictiveControl
from integration_tests.latched_plant import LatchedPlant
from integration_tests.test_mpc_run_response import learn, quarters, wander

A, B = "climate.a", "climate.b"
NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


class Storage:
    key = "memory"

    def __init__(self):
        self.data = None

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data):
        self.data = deepcopy(data)


class Host:
    zone = UTC

    def __init__(self):
        self.clock, self.states, self.stores = NOW, {}, {}

    def now(self):
        return self.clock

    def local(self, moment):
        return moment.astimezone(UTC)

    def state(self, entity):
        return self.states.get(entity)

    def storage(self, name):
        return self.stores.setdefault(name, Storage())

    def seed_path(self, suffix):
        return Path("/nonexistent") / suffix

    async def run(self, function, *args):
        return function(*args)

    def comfort_sensors(self):
        return {}

    def report(self, entity, value, **attributes):
        self.states[entity] = SimpleNamespace(
            entity_id=entity,
            state=str(value),
            attributes=attributes,
            last_reported=self.clock,
            last_updated=self.clock,
        )


class Rig:
    """Real MPC, fake host. Two heads, the second one normally off."""

    def __init__(self, host=None):
        self.host = host or Host()
        units = [
            {"climate": e, "temperature": "sensor." + e.split(".")[1]} for e in (A, B)
        ]
        self.native = SimpleNamespace(
            host=self.host,
            devices=[A, B],
            units=units,
            entry=SimpleNamespace(
                entry_id="x",
                data={
                    "units": units,
                    "power_sensor": "sensor.p",
                    "outdoor_temperature": "sensor.o",
                },
            ),
            fan=SimpleNamespace(config={}),
            data={
                "observed": {A: ["heat", 24, "20%"], B: ["off", 20, "20%"]},
                "pending": None,
            },
            _fresh=lambda i: True,
            _unused_report=lambda i: True,
        )
        self.mpc = PredictiveControl(self.native, self.host)

    async def step(
        self,
        room,
        setpoint,
        watts,
        *,
        minutes=15,
        trend=0.0,
        head=None,
        other="off",
        command=None,
        priority=False,
        fresh=True,
        blocked=False,
        extra=None,
        device=(16, 30),
    ):
        host = self.host
        host.clock += timedelta(minutes=minutes)
        head = round((room + 1.6) * 2) / 2 if head is None else head
        head = None if head == "lost" else head
        host.report(A, "heat", temperature=setpoint, fan_mode="20%")
        host.report(B, other, temperature=20, fan_mode="20%")
        for entity, value in (
            ("sensor.a", room),
            ("sensor.b", 22.2),
            ("sensor.p", watts),
            ("sensor.o", 8),
        ):
            host.report(entity, value)
        self.mpc.prepare(host.clock, watts, 8, {}, False, fresh)
        self.mpc.return_bands = extra or {}
        common = {
            "min_c": 21.5,
            "max_c": 23,
            "step_c": 0.5,
            "device_min_c": device[0],
            "device_max_c": device[1],
        }
        profiles = [
            {
                **common,
                "mode": "heat",
                "setpoint_c": setpoint,
                "head_c": head,
                "blocked": blocked,
                "samples": [[900, room - trend], [300, room - trend / 3], [0, room]],
            },
            {
                **common,
                "mode": other,
                "setpoint_c": 20,
                "head_c": 23,
                "blocked": False,
                "samples": [[900, 22.2], [300, 22.2], [0, 22.2]],
            },
        ]
        return await self.mpc.decide(profiles, command, priority)


@pytest.fixture(scope="module")
def learned():
    state = learn(LatchedPlant(4), 700)
    # Records end just before the test clock starts.
    shift = NOW.timestamp() - state[A]["rows"][-1][0]
    for row in state[A]["rows"]:
        row[0] += shift
    for _ in range(rr.MIN_SCORED):
        rr.score(state[A]["score"], 0.1, 0.3, NOW.timestamp())
    return state


async def ready(learned):
    rig = Rig()
    await rig.mpc.load()
    rig.mpc.runs.state = deepcopy(learned)
    return rig


async def test_quarters_are_recorded_once_and_with_the_setting_that_followed():
    rig = Rig()
    await rig.mpc.load()
    await rig.step(22.0, 24, 340)
    await rig.step(22.0, 24.5, 340, minutes=1)
    await rig.step(21.9, 25, 340, minutes=10)
    rows = rig.mpc.runs.state[A]["rows"]
    assert len(rows) == 1 and rows[0][3] == 24.5
    await rig.step(21.9, 25, 340, minutes=4)
    assert len(rows) == 2 and rows[1][3] == 25
    assert B not in rig.mpc.runs.state


async def test_one_short_power_spike_is_no_start():
    rig = Rig()
    await rig.mpc.load()
    await rig.step(22.0, 24, 340)
    for minute, watts in enumerate((340, 340, 340, 340, 1700), 1):
        await rig.step(22.0, 24, watts, minutes=3)
    assert rig.mpc.runs.state[A]["rows"][-1][5] == 340


async def test_shared_or_unknown_power_teaches_nothing():
    rig = Rig()
    await rig.mpc.load()
    await rig.step(22.0, 24, 340, other="heat")
    await rig.step(22.0, 24, 340, fresh=False)
    assert rig.mpc.runs.state.get(A, {"rows": []})["rows"] == []


async def test_a_running_unit_gets_its_raise_handed_back(learned):
    rig = await ready(learned)
    choice = await rig.step(22.2, 25, 1000, trend=0.25)
    assert choice[0] == 0 and choice[1]["setpoint_c"] in (24, 24.5)
    decision = rig.mpc.diagnostics
    assert decision["basis"] == "run_response" and decision["reason"] == "less_heat"
    assert decision["change"] == choice[1]
    trace = rig.mpc.room_plans()[A]
    assert trace["setpoint_c"][0] == choice[1]["setpoint_c"]
    assert len(trace["room_c"]) == len(trace["setpoint_c"])
    assert rig.mpc.forecast["power_w"][0] is not None


async def test_an_unproven_model_only_observes(learned):
    rig = await ready(learned)
    rig.mpc.runs.state[A]["score"] = {}
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert "basis" not in rig.mpc.diagnostics
    assert rig.mpc.diagnostics["run_response"][A]["status"] == "observing"


@pytest.mark.parametrize(
    "case",
    [
        {"other": "heat"},
        {"fresh": False},
        {"blocked": True},
        {"command": {"index": 0, "from_c": 25, "to_c": 24.5}},
        {"priority": True},
    ],
)
async def test_it_never_acts_where_the_planner_may_not(learned, case):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25, **case)
    assert "basis" not in rig.mpc.diagnostics


async def test_never_less_heat_below_nor_more_heat_above_the_band(learned):
    for room, setpoint, watts in ((21.3, 25, 1000), (23.2, 23, 340)):
        rig = await ready(learned)
        choice = await rig.step(room, setpoint, watts)
        value = (choice[1] if choice else {}).get("setpoint_c", setpoint)
        assert value >= setpoint if room < 21.5 else value <= setpoint


async def test_knowledge_survives_a_restart_and_bad_storage(learned):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    await rig.mpc.save()
    again = Rig(rig.host)
    await again.mpc.load()
    assert again.mpc.runs.state == rig.mpc.runs.state
    rig.host.stores["mpc"].data["run_response"] = {A: "broken"}
    third = Rig(rig.host)
    await third.mpc.load()
    assert third.mpc.loaded and third.mpc.runs.state == {}
    # Only the unfinished quarter is dropped, as after every restart.
    kept = {k: v for k, v in rig.mpc.model.items() if k != "pending"}
    assert third.mpc.model == kept


async def test_a_failing_model_costs_no_decision(learned, monkeypatch):
    rig = await ready(learned)

    def broken(*_args):
        raise ZeroDivisionError

    monkeypatch.setattr(rr, "plan", broken)
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert rig.mpc.diagnostics["status"] == "active"
    assert "basis" not in rig.mpc.diagnostics


async def test_forecasts_are_scored_against_the_joint_model():
    rig = Rig()
    await rig.mpc.load()
    plant = LatchedPlant(6)
    rows = quarters(plant, wander(random.Random(2), 400))
    for row in rows:
        await rig.step(
            row["room_c"],
            row["setpoint_c"],
            row["power_w"],
            trend=row["trend"],
            head=row["head_c"],
            priority=True,
        )
    record = rig.mpc.runs.state[A]["score"]
    assert record["n"] > 100
    assert record["learned"] < record["base"]


async def test_a_lost_probe_never_controls_on_a_frozen_state(learned):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert rig.mpc.diagnostics["basis"] == "run_response"
    for room in (22.0, 21.9, 21.8):
        await rig.step(room, 25, 340, trend=-0.1, head="lost")
        assert "basis" not in rig.mpc.diagnostics


async def test_a_clock_set_back_resumes_without_future_quarters(learned):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    rig.host.clock -= timedelta(days=1)
    await rig.step(22.0, 24, 340)
    rows = rig.mpc.runs.state[A]["rows"]
    count = len(rows)
    # Not before the new time has lasted.
    assert rows[-1][0] > rig.host.clock.timestamp()
    for _ in range(6):
        await rig.step(22.0, 24, 340)
    # Its power knows nothing of the old clock.
    assert rows[-1][0] == rig.host.clock.timestamp() and rows[-1][5] == 340
    assert count - 110 < len(rows) < count


async def test_one_wrong_clock_reading_erases_nothing(learned):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    before = deepcopy(rig.mpc.runs.state[A]["rows"])
    right = rig.host.clock
    rig.host.clock = datetime(2020, 1, 1, tzinfo=UTC)
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert "basis" not in rig.mpc.diagnostics
    rig.host.clock = right
    await rig.step(22.2, 25, 1000, trend=0.25)
    rows = rig.mpc.runs.state[A]["rows"]
    assert rows[:-1] == before[-len(rows) + 1 :] and len(rows) > 600


async def test_an_announced_return_stays_with_the_joint_planner(learned):
    rig = await ready(learned)
    band = {
        "resume_ts": NOW.timestamp() + 3600,
        "home_min_c": 21.5,
        "home_max_c": 23,
    }
    await rig.step(22.2, 25, 1000, trend=0.25, extra={A: band})
    assert "basis" not in rig.mpc.diagnostics


async def test_a_proof_without_new_comparisons_expires(learned):
    rig = await ready(learned)
    rig.mpc.runs.state[A]["score"]["at"] -= rr.PROOF_S + 3600
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert "basis" not in rig.mpc.diagnostics
    assert rig.mpc.diagnostics["run_response"][A]["status"] == "observing"


async def test_one_missed_meter_report_does_not_stop_the_comparison():
    rig = Rig()
    await rig.mpc.load()
    rows = quarters(LatchedPlant(6), wander(random.Random(2), 300))
    for i, row in enumerate(rows):
        common = {"trend": row["trend"], "head": row["head_c"], "priority": True}
        values = row["room_c"], row["setpoint_c"], row["power_w"]
        await rig.step(*values, minutes=8, **common)
        await rig.step(*values, minutes=7, fresh=bool(i % 5 == 0), **common)
        await rig.step(*values, minutes=1, **common)
    assert rig.mpc.runs.state[A]["score"].get("n", 0) > 50


async def test_failing_diagnostics_or_learning_cost_no_decision(learned, monkeypatch):
    def broken(*_args, **_kwargs):
        raise ValueError

    rig = await ready(learned)
    monkeypatch.setattr(rig.mpc.runs, "summary", broken)
    choice = await rig.step(22.2, 25, 1000, trend=0.25)
    assert choice[1] and rig.mpc.diagnostics["status"] == "active"
    rig = await ready(learned)
    monkeypatch.setattr(rr, "observe", broken)
    assert await rig.step(22.2, 25, 1000, trend=0.25) is not None


def frame(**changes):
    unit = {
        "entity": A,
        "temperature": "sensor.a",
        "mode": "heat",
        "room_c": 22.2,
        "trend": 0.25,
        "setpoint_c": 25.0,
        "head_c": 24.0,
        "min_c": 21.5,
        "max_c": 23.0,
        "target_c": 22.25,
        "step_c": 0.5,
        "device_min_c": 16,
        "device_max_c": 30,
        "fan": 20,
        "options": [],
        "adjustable": True,
        "lower_above_c": None,
        "raise_to_c": None,
        **changes,
    }
    other = {**unit, "entity": B, "temperature": "sensor.b", "mode": "off"}
    return {
        "ts": NOW.timestamp() + 900,
        "outdoor_c": 8.0,
        "power_w": 1000.0,
        "power_fresh": True,
        "units": [unit, other],
    }


def joint_plan(index=None, change=None, quarters=8):
    ends = 8 + (quarters - 8) // 4
    return {
        "index": index,
        "change": change or {},
        "reason": "hold",
        "steps": [{"index": index, "change": change or {}}]
        + [{"index": None, "change": {}}] * (ends - 1),
        "rooms_c": [[22.2, 22.0]] * ends,
        "power_w": [500.0] * quarters,
        "energy_kwh": 1.0,
        "cost_eur": 0.3,
        "cost_horizon_h": quarters // 4,
    }


SLOT = {"price": 0.3, "solar_kw": 0, "flat": True}


async def improve(learned, view, plan, window=None, late=0, runs=None):
    async def run(function, *args):
        return function(*args)

    unit = view["units"][0]
    runs = runs or (await ready(learned)).mpc.runs
    assert rr.observe(
        runs.state,
        A,
        "sensor.a",
        {
            "ts": view["ts"],
            "room_c": 22.2,
            "trend": 0.25,
            "setpoint_c": unit["setpoint_c"],
            "head_c": 24.0,
            "power_w": view["power_w"],
            "outdoor_c": 8.0,
        },
    )
    runs.models[A] = rr.fit(runs.state[A]["rows"]), 1
    view = {**view, "ts": view["ts"] + late}
    return await runs.improve(run, view, plan, window or [SLOT] * 96, None)


async def test_lowering_stays_possible_above_the_trained_ceiling(learned):
    out = await improve(learned, frame(raise_to_c=23.9), joint_plan())
    assert out["change"]["setpoint_c"] == 24.0


async def test_an_outdated_quarter_does_not_control(learned):
    plan = joint_plan()
    assert await improve(learned, frame(), plan, late=960) is not plan
    assert await improve(learned, frame(), plan, late=1200) is plan


async def test_the_current_room_temperature_is_planned_with(learned, monkeypatch):
    seen = []
    monkeypatch.setattr(rr, "plan", lambda *a: seen.append(a[1]) or a[3])
    await improve(learned, frame(room_c=22.6, trend=-0.05), joint_plan())
    assert seen[0]["room_c"] == 22.6 and seen[0]["trend"] == -0.05


async def test_hourly_endpoints_show_the_end_of_each_hour(learned, monkeypatch):
    monkeypatch.setattr(
        rr,
        "forecast",
        lambda m, o, s: [{"room_c": i, "power_kw": 1} for i in range(len(s))],
    )
    out = await improve(learned, frame(), joint_plan(quarters=96))
    assert [row[0] for row in out["rooms_c"]] == [*range(8), *range(11, 96, 4)]


async def test_forecasts_are_compared_with_the_planners_own(learned, monkeypatch):
    rig = await ready(learned)
    seen = []

    def own(*_args):
        raise AssertionError

    async def observe(_run, _frame, _joint, predict):
        seen.append(predict)

    monkeypatch.setattr(rig.mpc, "_predictor", lambda frame: own)
    monkeypatch.setattr(rig.mpc.runs, "observe", observe)
    await rig.step(22.2, 25, 1000, priority=True)
    assert seen == [own]


async def test_every_lowering_step_respects_the_heating_limit(learned):
    free = await improve(learned, frame(), joint_plan())
    assert free["change"]["setpoint_c"] == 24.0
    # The first step is allowed, a second one from 24.5 is not.
    one = await improve(learned, frame(lower_above_c=24.5), joint_plan())
    assert one["change"]["setpoint_c"] == 24.5
    none = await improve(learned, frame(lower_above_c=25.0), joint_plan())
    assert none["change"].get("setpoint_c", 25.0) >= 25.0


async def test_raises_stop_at_the_device_and_the_trained_range(learned):
    cool = {"room_c": 21.6, "trend": -0.2, "setpoint_c": 23.0}
    view = {**frame(**cool), "power_w": 340.0}
    assert (await improve(learned, view, joint_plan()))["change"]["setpoint_c"] == 24.0
    for limit in ({"raise_to_c": 23.4}, {"device_max_c": 23.0}):
        view = {**frame(**cool, **limit), "power_w": 340.0}
        assert (await improve(learned, view, joint_plan()))["change"] == {}


async def test_fan_and_other_heads_stay_with_the_joint_plan(learned):
    for plan in (
        joint_plan(0, {"fan": 40}),
        joint_plan(1, {"mode": "heat"}),
        joint_plan(1, {"setpoint_c": 21}),
    ):
        assert await improve(learned, frame(), plan) is plan


async def test_a_price_driven_preheat_stays_with_the_joint_plan(learned):
    window = [{**SLOT, "flat": False}] * 96
    warm = frame(room_c=22.4, setpoint_c=24.0)
    raising = joint_plan(0, {"setpoint_c": 24.5})
    assert await improve(learned, warm, raising, window) is raising
    held = joint_plan()
    assert await improve(learned, frame(preheat_price=0.1), held, window) is held
    # Until the rise is confirmed, the raise must not be handed back either.
    runs = (await ready(learned)).mpc.runs
    assert await improve(learned, warm, raising, window, runs=runs) is raising
    later = {**frame(room_c=22.4, setpoint_c=24.5), "ts": NOW.timestamp() + 1800}
    assert await improve(learned, later, held, window, runs=runs) is held
    cold = {**frame(room_c=21.7, setpoint_c=24.5), "ts": NOW.timestamp() + 2700}
    assert await improve(learned, cold, held, window, runs=runs) is not held


async def test_published_plan_matches_the_new_path(learned):
    plan = joint_plan(quarters=96)
    out = await improve(learned, frame(), plan)
    assert len(out["rooms_c"]) == len(out["steps"]) == 30
    assert len(out["power_w"]) == 96
    assert out["energy_kwh"] == pytest.approx(sum(out["power_w"]) / 4000)
    assert out["cost_eur"] == pytest.approx(0.3 * out["energy_kwh"] / 12)
    assert all(row[1] == 22.0 for row in out["rooms_c"])
    # A second head on the same thermometer shows the same temperature.
    view = frame()
    view["units"][1]["temperature"] = "sensor.a"
    out = await improve(learned, view, joint_plan())
    assert all(row[0] == row[1] for row in out["rooms_c"])


async def test_cheap_solar_power_counts_in_the_plan(learned, monkeypatch):
    seen = []
    real = rr.plan

    def spy(*args):
        seen.append(args[-1])
        return real(*args)

    monkeypatch.setattr(rr, "plan", spy)
    window = [{"price": 0.4, "solar_kw": 1.0, "flat": False}] * 96

    async def run(function, *args):
        return function(*args)

    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    seen.clear()
    view = {**frame(), "ts": rig.host.clock.timestamp()}
    await rig.mpc.runs.improve(run, view, joint_plan(), window, 0.08)
    tariff = seen[0]
    assert tariff(0, 0.5) == pytest.approx(0.08)
    assert tariff(0, 2.0) == pytest.approx(0.24)


async def test_a_model_that_can_no_longer_be_fitted_is_dropped(learned, monkeypatch):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert rig.mpc.runs.models[A][0]
    monkeypatch.setattr(rr, "fit", lambda rows: None)
    for _ in range(5):
        await rig.step(22.2, 25, 1000, trend=0.25)
    assert rig.mpc.runs.models[A][0] is None
    assert "basis" not in rig.mpc.diagnostics


async def test_two_different_wrong_clock_readings_erase_nothing(learned):
    rig = await ready(learned)
    await rig.step(22.2, 25, 1000, trend=0.25)
    right, count = rig.host.clock, len(rig.mpc.runs.state[A]["rows"])
    for year in (1971, 2020):
        rig.host.clock = datetime(year, 1, 1, tzinfo=UTC)
        await rig.step(22.2, 25, 1000, trend=0.25)
    rig.host.clock = right
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert len(rig.mpc.runs.state[A]["rows"]) == count + 1
