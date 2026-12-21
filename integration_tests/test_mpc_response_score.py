import json
from custom_components.climatiq.core import response_score as score


def test_score_and_shared_probe():
    units = [
        dict(
            entity="a",
            temperature="shared",
            room_c=20,
            mode="heat",
            setpoint_c=21,
            fan=40,
        ),
        dict(
            entity="b",
            temperature="shared",
            room_c=20,
            mode="heat",
            setpoint_c=21,
            fan=40,
        ),
    ]
    result = dict(
        origin=dict(ts=0, units=units, power_w=500),
        actions=[{**units[0], "setpoint_c": 21.5}, units[1]],
        deltas=[0.2, 0.2],
        prediction=dict(rooms_c=[20.3, 20.3], power_w=1000),
        power_w=500,
    )
    state = {}
    score.record(state, result, 900)
    out = score.summary(json.loads(json.dumps(state)))
    assert out["setpoint"]["samples"] == 1
    assert abs(out["setpoint"]["mae"] - 0.1) < 1e-10
    assert out["energy"]["actual_change"] == 0.125
    assert out["energy"]["bias"] == 0.125
    assert out["fan"]["samples"] == 0


def test_ambiguous_action_excluded_from_response():
    unit = dict(entity="a", room_c=20, mode="heat", setpoint_c=21, fan=40)
    result = dict(
        origin=dict(ts=0, units=[unit], power_w=500),
        actions=[{**unit, "setpoint_c": 21.5, "fan": 60}],
        deltas=[0.2],
        prediction=dict(rooms_c=[20.3], power_w=1000),
        power_w=500,
    )
    state = {}
    score.record(state, result, 900)
    out = score.summary(state)
    assert out["setpoint"]["samples"] == out["fan"]["samples"] == 0
    assert out["energy"]["samples"] == 1
    result["actions"] = [{**unit, "setpoint_c": 21.5}]
    score.record(state, result, 901)
    assert out["setpoint"]["samples"] == 0
    assert score.summary(state)["setpoint"]["energy"]["samples"] == 1
