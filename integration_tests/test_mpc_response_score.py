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
    assert out["heating"]["samples"] == out["heating"]["energy"]["samples"] == 1
    assert out["heating"]["zones"].keys() == {"shared"}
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


def test_stable_fan_window_prospective_and_off_probes_share_one_meter():
    from custom_components.climatiq.core import mpc_learning
    from integration_tests.test_mpc_learning import frame

    model = {}

    def poll(t, speed, temp=22):
        packet = frame(t, fan=speed, room_c=temp)
        packet["units"].append({**packet["units"][1], "entity": "climate.c"})
        return mpc_learning.observe(model, packet)

    poll(0, 40)
    poll(30, 20)
    frozen = model["pending"]["prediction"]
    for t in (330, 630, 930):
        result = poll(t, 20, 21.8)
    assert result["prediction"] == frozen
    state = {}
    for _ in range(2):
        score.record(state, result, 930)
    report = score.summary(state)
    assert report["fan"]["samples"] == 1
    assert report["fan"]["directions"]["down"]["samples"] == 1
    assert report["fan"]["directions"]["up"]["samples"] == 0
    assert report["fan"]["zones"].keys() == {"climate.a"}
    assert report["heating"]["samples"] == 1
    assert report["cooling"]["samples"] == 2
    assert report["cooling"]["energy"]["samples"] == 1
    assert report["energy"]["persistence_mae"] == 0
    assert report["energy"]["skill_pct"] is None
    assert round(report["fan"]["persistence_mae"], 3) == 0.2
    assert score.expire(state, score.WINDOW + 931)
    assert score.summary(state)["fan"]["samples"] == 0


def test_cooling_requires_all_heads_off_and_fan_requires_numeric_speed():
    from integration_tests.test_mpc_learning import frame

    origin = frame(0, fan=0)
    for u in origin["units"]:
        u["temperature"] = "shared"
    result = dict(
        origin=origin,
        actions=[{**origin["units"][0], "fan": 40}, origin["units"][1]],
        deltas=[0.2, 0.2],
        prediction=dict(rooms_c=[22.2, 22.2], power_w=1000),
        power_w=None,
    )
    state = {}
    score.record(state, result, 900)
    assert not any(m["samples"] for m in score.summary(state).values())


def test_heating_quarters_count_once_across_rooms():
    units = [
        dict(entity=key, room_c=20, mode="heat", setpoint_c=21, fan=40)
        for key in ("a", "b")
    ]
    state = {}
    for q in range(95):
        result = dict(
            origin=dict(ts=q * 900, units=units, power_w=500),
            actions=units,
            deltas=[0.1, 0.2],
            prediction=dict(rooms_c=[20.1, 20.2], power_w=600),
            power_w=600,
        )
        score.record(state, result, (q + 1) * 900)
    metrics = score.summary(state)["heating"]
    assert metrics["samples"] == 190
    assert metrics["energy"]["samples"] == 95
    assert (
        score.day_accuracy(state, 95 * 900)["day_horizon_reason"]
        == "insufficient_history"
    )
    score.expire(state, 95 * 900 + 8 * 86400)
    assert state["heating"] == []
