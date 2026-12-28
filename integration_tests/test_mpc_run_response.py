"""Learned waiting, running and stopping of one head, without fixed device rules."""

import json
import random

import pytest

from custom_components.climatiq.core import run_response as rr
from integration_tests.latched_plant import LatchedPlant

A = "climate.a"


def quarters(plant, setpoints):
    """Quarter records of a plant driven through the given setpoints."""
    rows = []
    for setpoint in setpoints:
        unit = plant.frame(setpoint)["units"][0]
        rows.append(
            {
                "ts": plant.ts,
                "room_c": unit["room_c"],
                "trend": unit["trend"],
                "setpoint_c": setpoint,
                "head_c": unit["head_c"],
                "power_w": plant.frame(setpoint)["power_w"],
                "outdoor_c": plant.outdoor,
            }
        )
        for _ in range(3):
            plant.tick(setpoint)
    return rows


def wander(rng, n):
    out = []
    while len(out) < n:
        out += [rng.choice([22.5, 23, 23.5, 24, 24.5, 25, 25.5])] * rng.randint(2, 12)
    return out[:n]


def learn(plant, n=700, seed=3):
    state = {}
    for row in quarters(plant, wander(random.Random(seed), n)):
        rr.observe(state, A, "sensor.a", row)
    return state


@pytest.fixture(scope="module")
def latched():
    return learn(LatchedPlant(4))


def test_running_level_is_found_in_the_meter_not_assumed(latched):
    level = rr.running_level(latched[A]["rows"])
    assert 350 < level < 500
    # The same plant behind a meter with another base load and scale.
    scaled = [[*r[:5], r[5] * 2.0, *r[6:]] for r in latched[A]["rows"]]
    assert rr.running_level(scaled) == pytest.approx(2 * level, rel=0.08)
    # A meter that never shows two levels resolves nothing.
    flat = [[*r[:5], 400.0, *r[6:]] for r in latched[A]["rows"]]
    assert rr.running_level(flat) is None
    assert rr.fit(flat) is None


def test_start_is_more_likely_with_a_larger_demand(latched):
    model = rr.fit(latched[A]["rows"])
    weak = rr.start_probability(model, 0.0, idle=2)
    strong = rr.start_probability(model, 2.5, idle=2)
    assert strong > weak + 0.2
    assert rr.stop_probability(model, -1.5) > rr.stop_probability(model, 0.5) + 0.2


def test_few_quarters_or_few_starts_teach_nothing():
    assert rr.fit([]) is None
    plant = LatchedPlant(4)
    state = {}
    for row in quarters(plant, [16.0] * 300):
        rr.observe(state, A, "sensor.a", row)
    assert rr.fit(state[A]["rows"]) is None


def test_gaps_and_a_new_sensor_never_join_quarters(latched):
    state = {}
    rows = quarters(LatchedPlant(4), [24.0] * 4)
    rr.observe(state, A, "sensor.a", rows[0])
    rr.observe(state, A, "sensor.a", {**rows[2]})
    assert rr.pairs(state[A]["rows"]) == []
    rr.observe(state, A, "sensor.a", rows[3])
    assert len(rr.pairs(state[A]["rows"])) == 1
    rr.observe(state, A, "sensor.other", rows[3])
    assert len(state[A]["rows"]) == 1


def test_state_is_bounded_survives_json_and_drops_nonsense(latched):
    state = learn(LatchedPlant(5), rr.MAX_ROWS + 50)
    assert len(state[A]["rows"]) == rr.MAX_ROWS
    copy = json.loads(json.dumps(state))
    assert rr.restore(copy) == state
    for broken in (
        None,
        [],
        {A: 3},
        {A: {"schema": 99}},
        {A: {**copy[A], "rows": [[1]]}},
        {A: {**copy[A], "rows": [[float("nan")] * 7]}},
    ):
        assert rr.restore(broken) == {}


def test_forecast_beats_persistence_two_hours_ahead(latched):
    model = rr.fit(latched[A]["rows"])
    plant = LatchedPlant(11)
    rows = quarters(plant, wander(random.Random(8), 500))
    packed = {}
    for row in rows:
        rr.observe(packed, A, "sensor.a", row)
    packed = packed[A]["rows"]
    learned = still = 0
    for i in range(20, len(packed) - 8, 4):
        start = rr.start(model, packed[: i + 1])
        path = rr.forecast(model, start, [r[3] for r in packed[i : i + 8]])
        learned += abs(path[-1]["room_c"] - packed[i + 8][1])
        still += abs(packed[i][1] - packed[i + 8][1])
    assert learned < 0.7 * still


def test_plan_hands_the_raise_back_once_the_unit_runs(latched):
    """The observed fault: a raised setpoint kept after the start overshoots."""
    model = rr.fit(latched[A]["rows"])
    unit = {"min_c": 21.5, "max_c": 23.0, "target_c": 22.25}
    running = {
        "room_c": 22.2,
        "trend": 0.25,
        "on": True,
        "idle": 0,
        "power_kw": 1.0,
        "offset_k": 1.6,
        "outdoor_c": 8.0,
    }
    grid = [23.5, 24.0, 24.5, 25.0, 25.5, 26.0]
    assert rr.plan(model, running, unit, 25.0, grid, [0.3] * 12) < 25.0
    # Cooling and not running: ask early, before the lower limit is reached.
    waiting = {**running, "trend": -0.1, "on": False, "idle": 3, "power_kw": 0.34}
    cool = {**waiting, "room_c": 21.8}
    assert rr.plan(model, cool, unit, 23.5, [23.0, *grid], [0.3] * 12) > 23.5


def test_only_a_proven_forecast_may_control():
    score = {}
    for _ in range(rr.MIN_SCORED - 1):
        rr.score(score, 0.1, 0.3)
    assert not rr.proven(score)
    rr.score(score, 0.1, 0.3)
    assert rr.proven(score)
    # Losing the advantage for good takes control away again.
    for _ in range(300):
        rr.score(score, 0.4, 0.3)
    assert not rr.proven(score)
    # Forecasts as good as the joint model's earn it back.
    for _ in range(600):
        rr.score(score, 0.29, 0.3)
    assert rr.proven(score)


def test_control_does_not_flap_around_equal_errors():
    score, changes, last = {}, 0, False
    rng = random.Random(1)
    for _ in range(3000):
        rr.score(score, 0.3 * rng.uniform(0.5, 1.5), 0.3 * rng.uniform(0.5, 1.5))
        changes += rr.proven(score) != last
        last = rr.proven(score)
    assert changes <= 1


def test_a_score_from_storage_keeps_its_decision(latched):
    state = json.loads(json.dumps(latched))
    for _ in range(200):
        rr.score(state[A]["score"], 0.1, 0.3)
    assert rr.proven(rr.restore(json.loads(json.dumps(state)))[A]["score"])
    state[A]["score"]["active"] = "yes"
    assert rr.restore(state) == {}
