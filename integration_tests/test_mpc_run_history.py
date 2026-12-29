"""Starts and stops are learned from recorded history, not collected again."""

from copy import deepcopy
import random

import pytest

from custom_components.climatiq import run_control, run_history
from custom_components.climatiq.core import mpc_learning
from custom_components.climatiq.core import run_response as rr
from integration_tests.latched_plant import LatchedPlant
from integration_tests.test_mpc_run_control import A, B, NOW, Host, Rig
from integration_tests.test_mpc_run_response import wander

END = NOW.timestamp()
DAY = 96


def record(days=8, seed=4, other=None):
    """What a Recorder would hold of one heating head and an idle one."""
    plant, settings = LatchedPlant(seed), wander(random.Random(3), days * DAY)
    shift = END - days * 86400 - plant.ts
    states = {k: [] for k in (A, B, "sensor.a", "sensor.b", "sensor.o")}
    power, last = [], {}

    def report(ts, entity, state, **attributes):
        if last.get(entity) != (state, attributes):
            last[entity] = state, attributes
            states[entity].append((ts, str(state), attributes))

    for n, setpoint in enumerate(settings):
        for _ in range(3):
            ts = plant.ts + shift
            head = plant.frame(setpoint)["units"][0]["head_c"]
            report(
                ts,
                A,
                "heat",
                temperature=setpoint,
                current_temperature=head,
                fan_mode="20%",
            )
            mode = other(n) if other else "off"
            report(ts, B, mode, temperature=20, current_temperature=23, fan_mode="20%")
            report(ts, "sensor.a", round(plant.room, 2))
            # A quiet sensor still reports now and then.
            report(ts, "sensor.b", 22.2 + 0.01 * (n % 2))
            report(ts, "sensor.o", round(plant.outdoor, 1))
            plant.tick(setpoint)
            power.append((ts, plant.watts))
    return states, power


class Recorder(Host):
    celsius = True

    def __init__(self, states, power):
        super().__init__()
        self.past, self.power, self.reads = states, power, 0

    async def recorded(self, entities, start, end):
        self.reads += 1
        return {
            e: [r for r in self.past.get(e, []) if start <= r[0] <= end]
            for e in entities
        }

    async def power_means(self, entity, start, end):
        return [r for r in self.power if start <= r[0] <= end]


@pytest.fixture(scope="module")
def past():
    return record()


@pytest.fixture(scope="module")
def trained(past):
    """A joint model that already learned from the same days."""
    units = [
        {"climate": A, "temperature": "sensor.a"},
        {"climate": B, "temperature": "sensor.b"},
    ]
    recorded = run_history.Recorded(units, "sensor.o", *past)
    model = {}
    for k in range(8 * 288):
        if frame := recorded.frame(END - 8 * 86400 + 300 * k):
            mpc_learning.observe(model, frame)
    mpc_learning.reset_pending(model)
    return model


async def rig_for(past, trained=None):
    rig = Rig(Recorder(*past))
    await rig.mpc.load()
    if trained:
        rig.mpc.model = deepcopy(trained)
    return rig


async def test_a_new_method_starts_with_the_recorded_days(past, trained):
    rig = await rig_for(past, trained)
    await rig.mpc.seed_runs()
    record = rig.mpc.runs.state[A]
    assert len(record["rows"]) > 700
    assert B not in rig.mpc.runs.state
    assert rr.fit(record["rows"])["starts"] >= rr.MIN_EVENTS
    assert record["score"]["n"] >= rr.MIN_SCORED
    assert rr.proven(record["score"], END)
    # The next quarter already plans with it.
    await rig.step(22.2, 25, 1000, trend=0.25)
    assert rig.mpc.diagnostics["run_response"][A]["status"] == "active"


async def test_each_forecast_sees_only_earlier_quarters(past, trained, monkeypatch):
    rig = await rig_for(past, trained)
    seen, real = [], run_control.run_response.score

    def fit(rows):
        seen.append(rows[-1][0])
        return original(rows)

    def score(record, learned, base, now):
        assert seen[-1] <= now
        return real(record, learned, base, now)

    original = rr.fit
    monkeypatch.setattr(rr, "fit", fit)
    monkeypatch.setattr(rr, "score", score)
    await rig.mpc.seed_runs()
    assert seen == sorted(seen) and len(seen) > 20


async def test_an_untrained_joint_model_proves_nothing(past):
    rig = await rig_for(past)
    await rig.mpc.seed_runs()
    record = rig.mpc.runs.state[A]
    assert len(record["rows"]) > 700 and record["score"] == {}


async def test_live_quarters_win_and_history_is_read_once(past, trained):
    rig = await rig_for(past, trained)
    live = [END - 900 * k for k in range(100, 0, -1)]
    for ts in live:
        rr.observe(
            rig.mpc.runs.state,
            A,
            "sensor.a",
            {
                "ts": ts,
                "room_c": 19.0,
                "trend": 0.0,
                "setpoint_c": 24,
                "head_c": 21,
                "power_w": 340,
                "outdoor_c": 8,
            },
        )
    await rig.mpc.seed_runs()
    rows = rig.mpc.runs.state[A]["rows"]
    assert [r[0] for r in rows[-100:]] == live and all(r[1] == 19 for r in rows[-100:])
    assert rows[-101][0] <= live[0] - 900 and len(rows) > 600
    assert all(a[0] < b[0] for a, b in zip(rows, rows[1:]))
    count = len(rows)
    await rig.mpc.save()
    again = Rig(rig.host)
    await again.mpc.load()
    await again.mpc.seed_runs()
    assert again.host.reads == 1
    assert len(again.mpc.runs.state[A]["rows"]) == count


async def test_shared_power_and_outages_teach_nothing():
    states, power = record(3, other=lambda n: "heat" if n < DAY else "off")
    outage = END - 86400
    states[A].append((outage, "unavailable", {}))
    states[A].append(
        (
            outage + 7200,
            "heat",
            {"temperature": 24, "fan_mode": "20%", "current_temperature": 24},
        )
    )
    states[A] = [r for r in states[A] if not outage < r[0] < outage + 7200]
    # The meter was silent for an hour.
    power = [r for r in power if not outage + 20000 <= r[0] < outage + 23600]
    rig = await rig_for((states, power))
    await rig.mpc.seed_runs()
    stamps = [r[0] for r in rig.mpc.runs.state[A]["rows"]]
    assert min(stamps) >= END - 2 * 86400
    assert not any(outage <= t < outage + 7200 for t in stamps)
    assert not any(outage + 20900 <= t < outage + 23600 for t in stamps)


async def test_a_setting_that_followed_belongs_to_its_quarter(past):
    states, power = past
    units = [
        {"climate": A, "temperature": "sensor.a"},
        {"climate": B, "temperature": "sensor.b"},
    ]
    ts = END - 900
    states = {
        **states,
        A: [
            *states[A],
            (
                ts + 30,
                "heat",
                {"temperature": 28, "current_temperature": 24, "fan_mode": "20%"},
            ),
        ],
    }
    recorded = run_history.Recorded(units, "sensor.o", states, power)
    assert recorded.quarters(END)[A][-1]["setpoint_c"] == 28


async def test_one_short_spike_is_no_recorded_start(past):
    states, power = past
    units = [
        {"climate": A, "temperature": "sensor.a"},
        {"climate": B, "temperature": "sensor.b"},
    ]
    flat = [(t, 3000.0 if t == END - 600 else 340.0) for t, _ in power]
    recorded = run_history.Recorded(units, "sensor.o", states, flat)
    assert recorded.frame(END)["power_w"] == 340


@pytest.mark.parametrize("fault", ["recorded", "power_means"])
async def test_a_failing_recorder_costs_nothing(past, trained, monkeypatch, fault):
    rig = await rig_for(past, trained)

    async def broken(*_args):
        raise RuntimeError("no recorder")

    monkeypatch.setattr(rig.host, fault, broken)
    await rig.mpc.seed_runs()
    assert rig.mpc.runs.state == {}
    await rig.step(22.2, 24, 340)
    assert rig.mpc.diagnostics["status"] == "active"
