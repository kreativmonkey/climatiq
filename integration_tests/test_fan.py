"""Boundary and evidence tests for the pure fan planner."""

import copy
import json

import pytest

from app.fan import plan


def payload(temperatures=(20, 20, 20), **changes):
    result = {
        "min_c": 21,
        "max_c": 23,
        "setpoint_c": 23,
        "samples": [[586 - i * 293, value] for i, value in enumerate(temperatures)],
        "assist": True,
        "explore": True,
    }
    result.update(changes)
    return result


def test_assist_jitter_and_purity():
    data = payload()
    original = copy.deepcopy(data)
    assert plan(data) == {"action": "assist", "reason": "stalled_below_comfort"}
    assert data == original
    assert json.loads(json.dumps(plan(data))) == plan(data)


@pytest.mark.parametrize(
    "changes",
    [
        {"assist": False},
        {"setpoint_c": 22.5},
        {"samples": [[600, 21], [300, 20], [0, 20]]},
        {"samples": [[600, 20], [300, 20.05], [0, 20.05]]},
        {"samples": [[600, 20], [300, 19.99], [0, 20]]},
        {"samples": [[600, 20], [300, 21], [0, 20]]},
    ],
)
def test_assist_requires_all_conditions(changes):
    assert plan(payload(**changes))["action"] == "hold"


def test_assist_net_warming_boundary():
    assert plan(payload((20, 20.04, 20.04)))["action"] == "assist"


@pytest.mark.parametrize("temperature", [21.25, 21.5, 22])
def test_explore(temperature):
    assert plan(payload((temperature,) * 3))["action"] == "explore"


@pytest.mark.parametrize(
    "temperatures,changes",
    [
        ((21, 21, 21), {}),
        ((23, 23, 23), {}),
        ((20, 21.5, 21.5), {}),
        ((21.249, 21.249, 21.249), {}),
        ((22.001, 22.001, 22.001), {}),
        ((21.5, 21.5, 21.5), {"setpoint_c": 21.49}),
        ((21.5, 21.5, 21.5), {"explore": False}),
        ((21.5, 21.55, 21.5), {}),
        ((21.5, 21.53, 21.56), {}),
        ((21.56, 21.53, 21.5), {}),
        ((21.3, 21.3, 21.3), {"max_c": 21.5}),
    ],
)
def test_explore_conservative(temperatures, changes):
    assert plan(payload(temperatures, **changes))["action"] == "hold"


@pytest.mark.parametrize(
    "samples,action",
    [
        ([], "hold"),
        ([[300, 20], [0, 20]], "hold"),
        ([[540, 20], [270, 20], [0, 20]], "hold"),  # under ten minutes
        ([[1319, 20], [1026, 20], [733, 20]], "hold"),  # newest > 2.5 intervals
        ([[1318, 20], [1025, 20], [732, 20]], "assist"),  # one report missing
        ([[620, 20], [310, 20], [0, 20]], "assist"),
        ([[1200, 20], [600, 20], [0, 20]], "assist"),
        ([[900, 20], [600, 20], [0, 20]], "hold"),  # unknown cadence
        ([[3600, 25], [586, 20], [293, 20], [0, 20]], "assist"),
        ([[900, 20], [586, 20], [293, 20], [0, 20]], "assist"),
    ],
)
def test_evidence_window(samples, action):
    assert plan(payload(samples=samples))["action"] == action


@pytest.mark.parametrize("period", [300.1, 360, 600])
def test_learned_cadence_drives_fan_evidence(period):
    samples = [[2 * period, 20], [period, 20], [0, 20]]
    assert plan(payload(samples=samples, report_interval_s=period))["action"] == (
        "assist"
    )
    # HA knows the sensor reports every minute: these are missing reports.
    assert plan(payload(samples=samples, report_interval_s=60)) == {
        "action": "hold",
        "reason": "evidence_gap",
    }


@pytest.mark.parametrize("bad", [0, 1801, True, "60"])
def test_invalid_report_interval(bad):
    with pytest.raises(ValueError):
        plan(payload(report_interval_s=bad))


@pytest.mark.parametrize(
    "value", [None, True, "21", float("nan"), float("inf"), 10**400]
)
@pytest.mark.parametrize("key", ["min_c", "max_c", "setpoint_c"])
def test_invalid_numbers(key, value):
    with pytest.raises(ValueError):
        plan(payload(**{key: value}))


@pytest.mark.parametrize(
    "changes",
    [
        {"min_c": 23},
        {"max_c": 20},
        {"min_c": -274},
        {"setpoint_c": 1001},
        {"assist": 1},
        {"explore": None},
        {"samples": None},
        {"samples": [[0, 20]] * 241},
        {"samples": [[3601, 20]]},
        {"samples": [[-1, 20]]},
        {"samples": [[0, 20], [1, 20]]},
        {"samples": [[1, 20], [1, 20]]},
        {"samples": [[True, 20]]},
        {"samples": [[0, None]]},
        {"samples": [[0, float("nan")]]},
        {"samples": [[float("inf"), 20]]},
        {"samples": [(0, 20)]},
        {"samples": [[0, 20, 21]]},
        {"samples": [[0, -274]]},
        {"extra": 1},
    ],
)
def test_malformed_payload(changes):
    with pytest.raises(ValueError):
        plan(payload(**changes))


@pytest.mark.parametrize("data", [None, [], {}, "payload"])
def test_invalid_schema(data):
    with pytest.raises(ValueError):
        plan(data)


def test_missing_fields():
    for key in payload():
        data = payload()
        del data[key]
        with pytest.raises(ValueError):
            plan(data)


def test_sample_limit_inclusive():
    # Gaps under 10 s are resends; HA polls every 30 s anyway.
    samples = [[i * 15, 20] for i in reversed(range(240))]
    assert plan(payload(samples=samples))["action"] == "assist"


def test_plausible_silence_bridges_fan_evidence():
    samples = [[3500, 20], [3400, 20], [3300, 20], [0, 20]]
    data = payload(samples=samples, report_interval_s=100)
    assert plan(data)["reason"] == "evidence_gap"
    assert plan({**data, "silence": "plausible"})["action"] == "assist"
    with pytest.raises(ValueError):
        plan({**data, "silence": "suspicious"})
