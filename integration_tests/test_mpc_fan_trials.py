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


def trial(
    state,
    *,
    now=T0,
    rooms=(22.0, 22.0, 22.1),
    counterfactual=21.95,
    power=(400, 520),
    others=((), (), ()),
    head=25.5,
):
    """Run one complete trial. Returns the commands the MPC had to execute."""
    commands = []
    proposal = due(state, now)
    assert proposal["due"], proposal
    fr.start(
        state, E, unit(room=rooms[0]), to=40, outdoor=3.0, now_ts=now, others=others[0]
    )
    # Baseline at the old level.
    for t in range(0, 900, 300):
        commands.append(
            fr.step(
                state,
                E,
                unit(room=rooms[0]),
                now_ts=now + t,
                power=power[0],
                others=others[0],
            )
        )
    commands.append(
        fr.step(
            state,
            E,
            unit(room=rooms[1]),
            now_ts=now + 900,
            power=power[0],
            others=others[0],
        )
    )
    # The probe starts with the confirmed echo.
    commands.append(
        fr.step(
            state,
            E,
            unit(room=rooms[1], fan=40),
            now_ts=now + 960,
            power=power[1],
            others=others[1],
        )
    )
    fr.set_counterfactual(state, E, counterfactual)
    for t in range(960, 2760, 300):
        commands.append(
            fr.step(
                state,
                E,
                unit(room=rooms[1], fan=40),
                now_ts=now + t,
                power=power[1],
                others=others[1],
            )
        )
    commands.append(
        fr.step(
            state,
            E,
            unit(room=rooms[2], fan=40, head=head),
            now_ts=now + 2760,
            power=power[1],
            others=others[2],
        )
    )
    commands.append(
        fr.step(
            state,
            E,
            unit(room=rooms[2], fan=20),
            now_ts=now + 2820,
            power=power[0],
            others=others[2],
        )
    )
    return [c for c in commands if c]


def test_trial_scheduled_inside_window_with_rate_limits():
    state = {}
    assert due(state)["due"] and due(state)["to"] == 40 and due(state)["from"] == 20
    # Room, trend, window, quiet, level and weather gates, each named.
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
    assert fr.locked(state, E)
    assert due(state)["reason"] == "trial_active"
    assert fr.step(state, E, unit(), now_ts=T0 + 600, power=400, others=()) is None
    assert fr.step(state, E, unit(), now_ts=T0 + 900, power=400, others=()) == "probe"
    assert fr.locked(state, E)
    commands = trial({})
    assert commands == ["probe", "return"]
    # Unlocked only once the fan is back at its original level.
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
    assert [
        m
        for m in mpc_policy._moves(path, [frame_unit], coarse=True)
        if m[0] is not None
    ] == []


def test_trial_aborts_on_band_exit_quiet_or_manual():
    for kind in ("band", "quiet", "manual", "setpoint", "window"):
        for phase in ("baseline", "probe"):
            state = {}
            fr.start(state, E, unit(), to=40, outdoor=3.0, now_ts=T0, others=())
            now, fan = T0 + 300, 20
            if phase == "probe":
                assert (
                    fr.step(state, E, unit(), now_ts=T0 + 900, power=400, others=())
                    == "probe"
                )
                fr.step(state, E, unit(fan=40), now_ts=T0 + 960, power=500, others=())
                now, fan = T0 + 1200, 40
            kw = dict(power=400, others=())
            current = unit(fan=fan)
            if kind == "band":
                current["room_c"] = 23.1
            elif kind == "setpoint":
                current["setpoint_c"] = 24.5
            elif kind == "quiet":
                kw["quiet"] = True
            elif kind == "manual":
                kw["manual"] = True
            else:
                kw["window"] = False
            command = fr.step(state, E, current, now_ts=now, **kw)
            # A probe hands the fan back, except after a manual change.
            expected = "return" if phase == "probe" and kind != "manual" else None
            assert command == expected, (kind, phase)
            assert state[E]["last"]["outcome"] == "aborted"
            assert state[E]["last"]["reason"] == kind
            assert not state[E]["results"]
            if expected:
                assert fr.locked(state, E)
                fr.step(state, E, unit(fan=20), now_ts=now + 60, power=400, others=())
            assert not fr.locked(state, E)


def test_effect_vs_counterfactual_recorded():
    state = {}
    trial(state)
    last = state[E]["last"]
    assert last["outcome"] == "completed"
    # (22.1 - 21.95) over two quarters, and 520 - 400 W.
    assert abs(last["rate_k"] - 0.075) < 1e-9
    assert last["power_w"] == 120
    assert last["head_offset_k"] == 3.4 and last["fan"] == 40
    assert fr.effect(state, E, 20, 40, 3.0) is None
    for k in (1, 2):
        trial(
            state,
            now=T0 + k * 4 * 3600,
            rooms=(22.0, 22.0, 22.2),
            counterfactual=21.95,
            power=(400, 460),
        )
    effect = fr.effect(state, E, 20, 40, 3.0)
    assert effect["n"] == 3
    assert abs(effect["rate_k"] - (0.075 + 0.125 + 0.125) / 3) < 1e-6
    assert abs(effect["power_w"] - (120 + 60 + 60) / 3) < 1e-3
    # Per outdoor bin: another weather bin has no evidence yet.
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
    assert fr.effect(state, E, 20, 40, 3.0) is None
    assert fr.wrap(state, lambda *a: None, {E: [20, 40]}) is not None
    for k in range(3):
        trial(state, now=T0 + k * 4 * 3600)
    assert fr.effect(state, E, 20, 40, 3.0)["n"] == 3

    # Proven levels change the forecast of a raised fan, relative to 20 %.
    def base(model, frame, actions):
        return {
            "rooms_c": [
                u["room_c"] + 0.01 * a["fan"] for u, a in zip(frame["units"], actions)
            ],
            "power_w": 400.0 + sum(a["fan"] for a in actions),
            "confidence": 0.9,
        }

    frame = {"outdoor_c": 3.0, "units": [unit(fan=20)]}
    raised = [unit(fan=40)]
    plain = base(None, frame, raised)
    wrapped = fr.wrap(state, base, {E: [20, 40]})(None, frame, raised)
    effect = fr.effect(state, E, 20, 40, 3.0)
    assert abs(wrapped["rooms_c"][0] - (22.0 + 0.2 + effect["rate_k"])) < 1e-9
    assert abs(wrapped["power_w"] - (420 + effect["power_w"])) < 1e-9
    assert plain["rooms_c"][0] == 22.4
    # The lower level and other weather keep the base forecast.
    assert fr.wrap(state, base, {E: [20, 40]})(None, frame, [unit(fan=20)]) == base(
        None, frame, [unit(fan=20)]
    )
    cold = {**frame, "outdoor_c": 12.0}
    assert fr.wrap(state, base, {E: [20, 40]})(None, cold, raised) == base(
        None, cold, raised
    )


def test_neutral_without_proven_effect_plans_identically():
    base = lambda *a: {"rooms_c": [22.0], "power_w": 400.0, "confidence": 0.9}  # noqa: E731
    for state in ({}, {E: {"x": 1}}):
        assert fr.wrap(state, base, {E: [20, 40]}) is base
    one = {}
    trial(one)
    assert fr.wrap(one, base, {E: [20, 40]}) is base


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
