"""MPC-scheduled fan trials and the learned fan effect, without HA."""

from copy import deepcopy
import json

from custom_components.climatiq.core import fan_response as fr
from custom_components.climatiq.core import mpc_policy

E, F = "climate.a", "climate.b"
T0 = 1.7e9


def unit(room=22.0, fan=20, setpoint=24.0, trend=0.0, mode="heat", head=24.0):
    return {
        "entity": E,
        "temperature": "sensor.a",
        "mode": mode,
        "room_c": room,
        "min_c": 21.5,
        "max_c": 23.0,
        "trend": trend,
        "fan": fan,
        "setpoint_c": setpoint,
        "head_c": head,
    }


def due(state, now=T0, **kw):
    args = dict(upper=40, outdoor=3.0, window=True, quiet=False)
    args.update({k: kw.pop(k) for k in list(kw) if k in args})
    return fr.due(state, E, unit(**kw), now_ts=now, **args)


def step(state, current, now, power=400, others=(), **kw):
    return fr.step(state, E, current, now_ts=now, power=power, others=others, **kw)


def trial(
    state,
    *,
    now=T0,
    rooms=(22.0, 22.0, 22.1),
    baseline_pred=22.0,
    counterfactual=21.95,
    power=(400, 520),
    jitter=0.0,
    every=60,
    others=((), (), ()),
    head=25.5,
):
    """Run one complete trial. Returns the commands the MPC had to execute."""
    commands = []
    assert due(state, now)["due"]
    fr.start(
        state, E, unit(room=rooms[0]), to=40, outdoor=3.0, now_ts=now, others=others[0]
    )
    fr.set_baseline_prediction(state, E, baseline_pred)
    for k, t in enumerate(range(0, 900, every)):
        noisy = power[0] + jitter * (1 if k % 2 else -1)
        commands.append(step(state, unit(room=rooms[0]), now + t, noisy, others[0]))
    commands.append(step(state, unit(room=rooms[1]), now + 900, power[0], others[0]))
    # The probe starts with the confirmed echo.
    commands.append(
        step(state, unit(room=rooms[1], fan=40), now + 960, power[1], others[1])
    )
    fr.set_counterfactual(state, E, counterfactual)
    for k, t in enumerate(range(1020, 2760, every)):
        noisy = power[1] + jitter * (1 if k % 2 else -1)
        commands.append(
            step(state, unit(room=rooms[1], fan=40), now + t, noisy, others[1])
        )
    commands.append(
        step(
            state,
            unit(room=rooms[2], fan=40, head=head),
            now + 2760,
            power[1],
            others[2],
        )
    )
    commands.append(
        step(state, unit(room=rooms[2], fan=20), now + 2820, power[0], others[2])
    )
    return [c for c in commands if c]


def test_trial_scheduled_inside_window_with_rate_limits():
    state = {}
    assert due(state)["due"] and due(state)["to"] == 40 and due(state)["from"] == 20
    for kw, reason in (
        (dict(room=21.65), "outside_band"),
        (dict(room=22.85), "outside_band"),
        (dict(trend=0.08), "not_flat"),
        (dict(window=False), "fan_hours"),
        (dict(quiet=True), "quiet_feedback"),
        (dict(upper=None), "no_level"),
        (dict(outdoor=None), "no_outdoor"),
        (dict(mode="off"), "not_heating"),
    ):
        assert due(state, **kw) == {"due": False, "reason": reason}, kw
    # At most one trial per three hours and four per day.
    now = T0
    for k in range(4):
        assert due(state, now)["due"], k
        fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=now, others=())
        fr.abort(state, E, "test", now)
        assert due(state, now + 3 * 3600 - 1) == {"due": False, "reason": "spacing"}
        now += 3 * 3600
    assert due(state, now) == {"due": False, "reason": "daily_limit"}
    assert due(state, T0 + 24 * 3600 + 1)["due"]


def test_trial_holds_setpoint_for_window():
    state = {}
    fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
    assert fr.locked(state, E) and fr.phase(state, E) == "baseline"
    assert due(state)["reason"] == "trial_active"
    assert step(state, unit(), T0 + 600) is None
    assert step(state, unit(), T0 + 900) == "probe"
    # Repeated until the echo arrives.
    assert step(state, unit(), T0 + 930) == "probe"
    assert fr.locked(state, E)
    assert trial({}) == ["probe", "return"]
    finished = {}
    trial(finished)
    assert not fr.locked(finished, E)
    # A planner never moves a locked unit.
    frame_unit = {
        **unit(),
        "options": [{"setpoint_c": 24.5}, {"fan": 40}],
        "locked": True,
        "target_c": 22.25,
        "step_c": 0.5,
    }
    path = mpc_policy._Path({"units": [frame_unit]})
    assert [m for m in mpc_policy._moves(path, [frame_unit]) if m[0] is not None] == []
    coarse = mpc_policy._moves(path, [frame_unit], coarse=True)
    assert [m for m in coarse if m[0] is not None] == []


def probing(state):
    fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
    assert step(state, unit(), T0 + 900) == "probe"
    step(state, unit(fan=40), T0 + 960)
    assert fr.phase(state, E) == "probe"


def test_trial_aborts_on_band_exit_quiet_or_manual():
    for kind in ("band", "quiet", "manual", "setpoint", "window"):
        for stage in ("baseline", "probe"):
            state = {}
            if stage == "probe":
                probing(state)
                now, fan = T0 + 1200, 40
            else:
                fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
                now, fan = T0 + 300, 20
            kw = {}
            current = unit(fan=fan)
            if kind == "band":
                current["room_c"] = 23.1
            elif kind == "setpoint":
                current["setpoint_c"] = 24.5
            elif kind == "quiet":
                kw["quiet"] = True
            elif kind == "manual" and stage == "probe":
                # Once raised, only a third fan level is a manual change.
                current["fan"] = 60
            elif kind == "manual":
                kw["manual"] = True
            else:
                kw["window"] = False
            command = step(state, current, now, **kw)
            expected = "return" if stage == "probe" and kind != "manual" else None
            assert command == expected, (kind, stage)
            assert state[E]["last"]["outcome"] == "aborted"
            assert state[E]["last"]["reason"] == kind
            assert not state[E]["results"]
            if expected:
                assert fr.locked(state, E)
                step(state, unit(fan=20), now + 60)
            assert not fr.locked(state, E)


def test_return_waits_until_the_fan_is_back():
    state = {}
    probing(state)
    # A conventional correction or a pause does not end the hand-back.
    assert fr.abort(state, E, "correction", T0 + 1000) == "return"
    for hours in (0.1, 1, 6, 30):
        assert step(state, unit(fan=40), T0 + hours * 3600, manual=True) == "return"
    # An unknown reading is not a manual change; a switched-off unit waits.
    assert step(state, unit(fan=0), T0 + 31 * 3600) == "return"
    assert step(state, unit(fan=40, mode="off"), T0 + 32 * 3600) is None
    assert fr.phase(state, E) == "returning"
    assert step(state, unit(fan=20), T0 + 33 * 3600) is None
    assert not fr.locked(state, E)
    # A third level after the trial: the user owns the fan.
    probing(state := {})
    fr.abort(state, E, "band", T0 + 1000)
    assert step(state, unit(fan=60), T0 + 1100) is None
    assert not fr.locked(state, E)


def test_unit_switched_off_mid_probe_returns_once_heating():
    state = {}
    probing(state)
    assert step(state, unit(fan=40, mode="off"), T0 + 1200) is None
    assert state[E]["last"]["reason"] == "off" and fr.phase(state, E) == "returning"
    assert step(state, unit(fan=40), T0 + 5000) == "return"


def test_restart_with_probe_written_during_baseline_returns():
    state = {}
    fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
    # The stored state still says baseline, but the probe reached the unit.
    assert step(state, unit(fan=40), T0 + 1000) == "return"
    assert state[E]["last"]["reason"] == "restart"
    assert step(state, unit(fan=40), T0 + 1100) == "return"
    assert step(state, unit(fan=20), T0 + 1200) is None and not fr.locked(state, E)
    # An unconfirmed probe hands back too.
    state = {}
    fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
    assert step(state, unit(), T0 + 900) == "probe"
    assert step(state, unit(), T0 + 900 + fr.CONFIRM_S) is None
    assert state[E]["last"]["reason"] == "unconfirmed" and not fr.locked(state, E)


def test_effect_vs_counterfactual_recorded():
    state = {}
    trial(state)
    last = state[E]["last"]
    assert last["outcome"] == "completed"
    # (22.1 - 21.95) over two quarters, no model bias, and 520 - 400 W.
    assert abs(last["rate_k"] - 0.075) < 1e-9
    assert last["power_w"] == 120
    assert last["head_offset_k"] == 3.4 and last["fan"] == 40
    assert fr.effect(state, E, 20, 40, 3.0) is None
    for k in (1, 2):
        trial(state, now=T0 + k * 4 * 3600, rooms=(22.0, 22.0, 22.2), power=(400, 460))
    effect = fr.effect(state, E, 20, 40, 3.0)
    assert effect["n"] == 3
    assert abs(effect["rate_k"] - (0.075 + 0.125 + 0.125) / 3) < 1e-6
    assert abs(effect["power_w"] - (120 + 60 + 60) / 3) < 1e-3
    assert fr.effect(state, E, 20, 40, 9.0) is None
    assert json.loads(json.dumps(state)) == state and fr.valid_state(state)
    summary = fr.summary(state, E, 3.0)
    assert summary["results"]["20>40"]["0"]["n"] == 3
    assert summary["proven"] == {
        "20>40": {
            "rate_k": round(effect["rate_k"], 4),
            "power_w": round(effect["power_w"], 1),
        }
    }


def test_model_bias_from_baseline_is_removed():
    state = {}
    # The model underpredicted the baseline quarter by 0.1 K.
    trial(state, baseline_pred=21.9)
    assert abs(state[E]["last"]["rate_k"] - (0.075 - 0.1)) < 1e-9
    # Without a baseline prediction there is no result.
    other = {}
    fr.start(other, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
    step(other, unit(), T0 + 900)
    step(other, unit(fan=40), T0 + 960)
    fr.set_counterfactual(other, E, 21.95)
    assert step(other, unit(fan=40), T0 + 2760) == "return"
    assert other[E]["last"]["reason"] == "no_counterfactual"


def test_power_needs_samples_and_precision():
    noisy = {}
    trial(noisy, jitter=200)
    assert noisy[E]["last"]["power_w"] is None
    assert abs(noisy[E]["last"]["rate_k"] - 0.075) < 1e-9
    sparse = {}
    trial(sparse, every=300)
    assert sparse[E]["last"]["power_w"] is None
    steady = {}
    trial(steady, jitter=10)
    assert abs(steady[E]["last"]["power_w"] - 120) < 5


def test_power_invalid_when_other_unit_moves():
    state = {}
    moved = (
        (("climate.b", "heat", 22.0, 20),),
        (("climate.b", "heat", 22.5, 20),),
        (("climate.b", "heat", 22.5, 20),),
    )
    trial(state, others=moved)
    last = state[E]["last"]
    assert last["outcome"] == "completed" and last["power_w"] is None
    assert abs(last["rate_k"] - 0.075) < 1e-9
    record = state[E]["results"]["20>40"]["0"]
    assert record[0] == 1 and record[2] == 0


def test_unproven_level_only_offered_as_trial():
    state = {}
    for k in range(3):
        trial(state, now=T0 + k * 4 * 3600)
    assert fr.effect(state, E, 20, 40, 3.0)["n"] == 3
    # Unmeasured power never counts as free.
    blind = deepcopy(state)
    blind[E]["results"]["20>40"]["0"][2] = 2
    assert fr.effect(blind, E, 20, 40, 3.0) is None
    base_fn = lambda *a: {"rooms_c": [22.0], "power_w": 1.0, "confidence": 1}  # noqa: E731
    assert fr.wrap(blind, base_fn, {E: [20, 40]}) is base_fn

    def base(model, frame, actions):
        return {
            "rooms_c": [
                u["room_c"] + 0.01 * a["fan"]
                for u, a in zip(frame["units"], actions, strict=True)
            ],
            "power_w": 400.0 + sum(a["fan"] for a in actions),
            "confidence": 0.9,
        }

    wrapped = fr.wrap(state, base, {E: [20, 40]})
    effect = fr.effect(state, E, 20, 40, 3.0)
    frame = {"outdoor_c": 3.0, "units": [unit(fan=20)]}
    raised = [unit(fan=40)]
    result = wrapped(None, frame, raised)
    assert abs(result["rooms_c"][0] - (22.0 + 0.2 + effect["rate_k"])) < 1e-9
    assert abs(result["power_w"] - (420 + effect["power_w"])) < 1e-9
    assert wrapped(None, frame, [unit(fan=20)]) == base(None, frame, [unit(fan=20)])
    cold = {**frame, "outdoor_c": 12.0}
    assert wrapped(None, cold, raised) == base(None, cold, raised)
    # The room effect lasts only as long as it was measured; power stays.
    for age, applied in ((1, True), (2, False), (None, False)):
        held = {**frame, "units": [{**unit(fan=40), "fan_quarters": age}]}
        result = wrapped(None, held, raised)
        expected = 22.2 + (effect["rate_k"] if applied else 0)
        assert abs(result["rooms_c"][0] - expected) < 1e-9, age
        assert abs(result["power_w"] - (420 + effect["power_w"])) < 1e-9


def test_neutral_without_proven_effect_plans_identically():
    base = lambda *a: {"rooms_c": [22.0], "power_w": 400.0, "confidence": 0.9}  # noqa: E731
    for state in ({}, {E: {"x": 1}}):
        assert fr.wrap(state, base, {E: [20, 40]}) is base
    one = {}
    trial(one)
    assert fr.wrap(one, base, {E: [20, 40]}) is base


def test_policy_counts_quarters_since_a_fan_change():
    units = [{**unit(), "options": [{"fan": 40}], "target_c": 22.25, "step_c": 0.5}]
    path = mpc_policy._Path({"ts": 0, "units": units, "power_w": 400})
    slot = {"price": 0.3, "solar_kw": 0, "flat": True}

    def predict(model, frame, actions):
        return {"rooms_c": [22.0], "power_w": 400.0, "confidence": 1.0}

    raised = mpc_policy._advance(path, (0, {"fan": 40}), predict, {}, slot, None, False)
    assert raised.frame["units"][0]["fan_quarters"] == 1
    held = mpc_policy._advance(raised, (None, {}), predict, {}, slot, None, False)
    assert held.frame["units"][0]["fan_quarters"] == 2
    plain = mpc_policy._advance(path, (None, {}), predict, {}, slot, None, False)
    assert plain.frame["units"][0].get("fan_quarters") is None


def test_invalid_state_restores_per_device_and_mapping_change_discards():
    state = {}
    trial(state)
    good = state[E]
    assert fr.restore({E: good, F: {"schema": 1}, 3: good}) == {E: good}
    assert fr.restore("x") == {} and fr.restore(None) == {}
    broken = deepcopy(good)
    broken["results"]["20>40"]["0"] = [1, 0.1, 5, 0.0]
    assert not fr.valid_state({E: broken})
    moved = unit()
    moved["temperature"] = "sensor.other"
    assert due(state, T0 + 10 * 3600)["due"]
    fr.start(state, E, moved, to=40, outdoor=3.0, now_ts=T0 + 10 * 3600, others=())
    assert state[E]["source"] == "sensor.other" and not state[E]["results"]
