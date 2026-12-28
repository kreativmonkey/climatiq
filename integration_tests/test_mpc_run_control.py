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
    ):
        host = self.host
        host.clock += timedelta(minutes=minutes)
        head = round((room + 1.6) * 2) / 2 if head is None else head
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
        common = {
            "min_c": 21.5,
            "max_c": 23,
            "step_c": 0.5,
            "device_min_c": 16,
            "device_max_c": 30,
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
        rr.score(state[A]["score"], 0.1, 0.3)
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
