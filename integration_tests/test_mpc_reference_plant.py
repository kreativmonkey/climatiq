"""The virtual thermostat uses the learned split plant without I/O."""

from copy import deepcopy
import json

import pytest

from custom_components.climatiq.core import mpc_learning, reference_plant


def _unit(entity="climate.a", **changes):
    return {
        "entity": entity,
        "temperature": "sensor.room",
        "mode": "off",
        "setpoint_c": 23,
        "fan": 60,
        "room_c": 21.5,
        "trend": 0.0,
        "min_c": 21,
        "max_c": 23,
        "device_min_c": 16,
        "device_max_c": 30,
        "step_c": 0.5,
        "can_start": True,
        **changes,
    }


def _frame(*units, **changes):
    return {"outdoor_c": 5, "power_w": 60, "units": list(units), **changes}


def _train(*units):
    """Record steady off and 40% heat at the test outdoor temperature."""
    state = {}
    start = 0
    for _ in range(24):
        for mode, delta, watts in (("off", -0.07, 15), ("heat", 0.13, 460)):
            mpc_learning.reset_pending(state)
            for offset in range(0, 901, 300):
                ts = start + offset
                settings = [
                    {
                        **unit,
                        "mode": mode if i == 0 else "off",
                        "fan": 40,
                        "setpoint_c": 22,
                        "reported_ts": ts,
                        "room_c": unit["room_c"] + delta * offset / 900,
                    }
                    for i, unit in enumerate(units)
                ]
                mpc_learning.observe(state, _frame(*settings, ts=ts, power_w=watts))
            start += 1200
    return state


def test_uses_both_model_predictions_with_transition_backoff_and_no_mutation():
    unit = _unit()
    model = _train(unit)
    frame = _frame(unit)
    before = deepcopy((model, frame))
    result = reference_plant.forecast(model, frame)
    baseline = mpc_learning.predict(model, frame, frame["units"])
    expected = mpc_learning.predict(model, frame, result["actions"])
    assert result["actions"] == [
        dict(entity="climate.a", mode="heat", setpoint_c=22, fan=40)
    ]
    assert expected["confidence"] == 0  # The off-to-heat transition was absent.
    assert 0 < result["confidence"] < baseline["confidence"]
    assert result["supported"] is True
    assert result["predicted_w"] == baseline["power_w"]
    assert result["reference_w"] == expected["power_w"]
    assert result["reference_rooms"] == {"sensor.room": expected["rooms_c"][0]}
    assert result["predicted_rooms"] == {"sensor.room": baseline["rooms_c"][0]}
    assert (model, frame) == before
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_rollout_carries_plant_state_across_reads_and_keeps_shared_probe():
    a = _unit(room_c=21.5)
    b = _unit("climate.b", room_c=21.5, can_start=False)
    start = reference_plant.forecast({}, _frame(a, b))
    previous = json.loads(json.dumps(start["next"]))
    assert len(start["reference_rooms"]) == 1
    assert start["actions"][0]["mode"] == "heat"
    assert start["actions"][1]["mode"] == "off"

    # The observed plant changes dramatically. Both heads still have the
    # shadow probe endpoint as their origin, with their own previous modes.
    current = _frame(
        dict(b, room_c=27), dict(a, room_c=27, can_start=False), power_w=3000
    )
    before = deepcopy((current, previous))
    result = reference_plant.forecast({}, current, previous)
    reanchored = reference_plant.forecast({}, current)
    assert [a["entity"] for a in result["actions"]] == ["climate.b", "climate.a"]
    assert [a["mode"] for a in result["actions"]] == ["off", "heat"]
    assert [a["mode"] for a in reanchored["actions"]] == ["off", "off"]
    assert result["predicted_rooms"] == reanchored["predicted_rooms"]
    assert result["predicted_w"] == reanchored["predicted_w"]
    assert result["reference_rooms"]["sensor.room"] < 23
    assert result["reference_w"] != reanchored["reference_w"]
    c = result["next"]["units"]["climate.a"]
    d = result["next"]["units"]["climate.b"]
    assert c["room_c"] == d["room_c"]
    assert (
        c["trend"]
        == d["trend"]
        == c["room_c"] - start["reference_rooms"]["sensor.room"]
    )
    assert (current, previous) == before


@pytest.mark.parametrize(
    "mode,room,can_start,expected",
    [
        ("off", 21.74, True, "heat"),
        ("off", 21.76, True, "off"),
        ("off", 20.0, False, "off"),
        ("heat", 22.24, False, "heat"),
        ("heat", 22.26, True, "off"),
        ("heat", 22.26, False, "heat"),
    ],
)
def test_conventional_hysteresis(mode, room, can_start, expected):
    frame = _frame(_unit(mode=mode, room_c=room, can_start=can_start))
    result = reference_plant.forecast({}, frame)
    assert result["actions"][0]["mode"] == expected


def test_shared_probe_intersection_and_single_new_start():
    a = _unit(room_c=21, min_c=20, max_c=23, fan_levels=[20, 50, 80])
    b = _unit("climate.b", room_c=21, min_c=22, max_c=26, fan_levels=[0, 30, 50])
    result = reference_plant.forecast({}, _frame(b, a))
    assert result["actions"] == [
        dict(entity="climate.b", mode="off", setpoint_c=22.5, fan=30),
        dict(entity="climate.a", mode="heat", setpoint_c=22.5, fan=50),
    ]
    running = reference_plant.forecast({}, _frame(dict(b, mode="heat"), a))
    assert [a["mode"] for a in running["actions"]] == ["heat", "off"]


def test_setpoint_grid_and_support_on_both_branches():
    unit = _unit(device_min_c=16.5, device_max_c=22.3, step_c=1)
    model = _train(unit)
    result = reference_plant.forecast(model, _frame(unit))
    assert result["actions"][0]["setpoint_c"] == 21.5
    assert result["supported"] is True

    unlearned_actual = reference_plant.forecast(model, _frame(dict(unit, mode="heat")))
    assert unlearned_actual["next"]["confidence"] > 0
    assert unlearned_actual["supported"] is False

    outside = reference_plant.forecast(model, _frame(unit, outdoor_c=-10))
    assert outside["supported"] is False
    assert outside["confidence"] == 0
    continued = reference_plant.forecast(model, _frame(unit), outside["next"])
    assert continued["supported"] is False
    assert reference_plant.forecast(model, _frame(unit))["supported"] is True

    # The model has evidence for the actual all-off operation. A two-head
    # reference start needs evidence for the corresponding combination.
    peer = _unit("climate.b", temperature="sensor.peer")
    both = reference_plant.forecast(_train(unit, peer), _frame(unit, peer))
    assert both["supported"] is False
    assert both["confidence"] == 0

    invalid = reference_plant.forecast(model, _frame(dict(unit, step_c=None)))
    assert invalid["supported"] is False
    assert invalid["actions"][0]["setpoint_c"] == unit["setpoint_c"]


def test_uses_only_validated_ventilation_impulse_on_both_branches():
    unit = _unit(air_k_h=-0.2, air_source="ventilation-a")
    model = _train(unit)
    frame = _frame(unit)
    baseline = reference_plant.forecast(model, frame)
    model["air_trials"] = {
        unit["entity"]: {"source": "ventilation-a", "errors": [[0.08, 0.03]] * 24}
    }
    result = reference_plant.forecast(model, frame)
    for key in ("reference_rooms", "predicted_rooms"):
        assert result[key]["sensor.room"] == pytest.approx(
            baseline[key]["sensor.room"] - 0.05
        )
    changed = reference_plant.forecast(
        model, _frame(dict(unit, air_source="ventilation-b"))
    )
    assert changed == baseline
