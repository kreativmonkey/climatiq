"""Learned fan feedback per indoor unit, without HA.

The fixtures follow a real living-room calibration with a vibration sensor
reporting every 30 s. The learner itself contains none of these numbers.
"""

from copy import deepcopy
import json
from math import exp

from custom_components.climatiq.core import device_response as dr
from custom_components.climatiq.core import fan_feedback as ff
from custom_components.climatiq.core import fan_response as fr

E = "climate.living"
SRC = "sensor.puck_rms"
T0 = 1.7e9
EVERY = 30

# Plateaus in m/s² by (mode, level, demand). 20 % behaves like an automatic level.
PLATEAU = {
    ("off", 0, None): 0.53,
    ("heat", 20, "none"): 1.05,
    ("heat", 40, "none"): 1.05,
    ("heat", 20, "low"): 1.6,
    ("heat", 20, "high"): 2.3,
    ("heat", 40, "high"): 2.6,
    ("heat", 60, "high"): 4.1,
    ("heat", 80, "high"): 5.4,
    ("heat", 100, "high"): 7.0,
}
# The fan needs minutes to spin up fully.
SPIN_S = 90


class Puck:
    """A vibration sensor on a fan that follows commands with a lag."""

    def __init__(self, state=None, entity=E):
        self.state = {} if state is None else state
        self.entity = entity
        self.t = T0
        self.value = PLATEAU[("off", 0, None)]
        self.k = 0

    def run(self, mode, level, demand, seconds, *, plateau=None, jitter=0.03):
        target = plateau if plateau is not None else PLATEAU[(mode, level, demand)]
        start, origin = self.value, self.t
        context = None if mode == "off" else "idle" if demand == "none" else "active"
        end = self.t + seconds
        while self.t < end:
            self.t += EVERY
            self.k += 1
            shape = 1 - exp(-(self.t - origin) / SPIN_S)
            noise = jitter * ((self.k * 7919) % 11 - 5) / 5
            self.value = start + (target - start) * shape
            ff.observe(
                self.state,
                self.entity,
                source=SRC,
                value=f"{self.value + noise:.3f}",
                reported_ts=self.t,
                now_ts=self.t + 1,
                mode=mode,
                level=level,
                command_ts=origin,
                context=context,
            )
        return self

    def assess(self):
        return ff.assess(self.state, self.entity, now_ts=self.t + 1)


def calibrated(rounds=3):
    puck = Puck()
    for _ in range(rounds):
        puck.run("off", 0, None, 1200)
        puck.run("heat", 20, "none", 1200)
        puck.run("heat", 20, "low", 1200)
        puck.run("heat", 20, "high", 1200)
        puck.run("heat", 40, "high", 1200)
        puck.run("heat", 100, "high", 1800)
    return puck


def test_learns_signatures_settle_and_classifies_levels():
    puck = calibrated()
    out = puck.assess()
    assert out["status"] == "measured", out
    sig = out["signatures"]
    assert {"off", "idle", "20", "40", "100"} <= set(sig)
    assert sig["off"]["q50"] < sig["idle"]["q50"] < sig["20"]["q50"]
    assert sig["40"]["q50"] < sig["100"]["q50"]
    # 100 % reaches its plateau only after minutes: the learned settle covers it.
    assert 60 <= out["settle_s"] <= 900
    assert out["actual"] == "level" and out["levels"] == [100]
    assert out["commanded"] == 100 and out["delivered"] is True
    # Commanded 40 % and confirmed.
    puck.run("heat", 40, "high", 1200)
    out = puck.assess()
    assert out["actual"] == "level" and 40 in out["levels"]
    assert out["delivered"] is True


def test_not_delivered_when_fan_stays_low_or_crawls():
    puck = calibrated()
    # 100 % commanded, but the fan keeps the 40 % signature.
    puck.run("heat", 100, "high", 1200, plateau=PLATEAU[("heat", 40, "high")])
    out = puck.assess()
    assert out["actual"] == "level" and out["levels"] == [40]
    assert out["delivered"] is False
    # A crawling fan while a level is commanded, without hvac_action context.
    puck.run("heat", 40, None, 1200, plateau=1.05)
    out = puck.assess()
    assert out["actual"] == "idle" and out["delivered"] is False
    # Below everything learned for heating: off.
    puck.run("heat", 40, None, 600, plateau=0.53)
    assert puck.assess()["actual"] == "off"
    assert puck.assess()["delivered"] is False


def test_delivered_unknown_while_settling():
    puck = calibrated()
    settle = puck.assess()["settle_s"]
    puck.run("heat", 40, "high", 60)
    assert settle > 60
    out = puck.assess()
    assert out["delivered"] is None and out["actual"] == "unknown"
    assert out["reason"] == "settling"


def test_indistinguishable_levels_merge():
    puck = Puck()
    for _ in range(3):
        puck.run("off", 0, None, 900)
        for level in (60, 80, 100):
            puck.run("heat", level, "high", 900, plateau=4.1)
        puck.run("heat", 20, "high", 900)
    puck.run("heat", 80, "high", 900, plateau=4.1)
    out = puck.assess()
    assert out["status"] == "measured"
    assert out["actual"] == "level" and out["levels"] == [60, 80, 100]
    assert out["delivered"] is True
    assert [60, 80, 100] in out["groups"]


def test_idle_detected_without_idle_signature():
    puck = Puck()
    for _ in range(3):
        puck.run("off", 0, None, 900)
        puck.run("heat", 40, "high", 900)
        puck.run("heat", 100, "high", 1200)
    assert "idle" not in puck.assess()["signatures"]
    # Between off and the lowest level learned for heating: crawling.
    puck.run("heat", 40, None, 900, plateau=1.05)
    out = puck.assess()
    assert out["actual"] == "idle" and out["delivered"] is False


def echo_sensor(values, *, numeric=False, commands=8, gap=900):
    """A sensor that repeats each command within a second and nothing else."""
    state, t = {}, T0
    levels = [40, 60, 80]
    for k in range(commands):
        level = levels[k % 3]
        # The command lands at t; the climate report shows it at the next cycle.
        ff.observe(
            state,
            E,
            source=SRC,
            value=values[level] if not numeric else f"{level:.1f}",
            reported_ts=t + 0.5,
            now_ts=t + 20,
            mode="heat",
            level=level,
            command_ts=t,
            context="active",
        )
        for s in range(60, gap, 60):
            # Later cycles see the same report again.
            ff.observe(
                state,
                E,
                source=SRC,
                value=values[level] if not numeric else f"{level:.1f}",
                reported_ts=t + 0.5,
                now_ts=t + s,
                mode="heat",
                level=level,
                context="active",
            )
        t += gap
    return state, t


def test_categorical_knx_echo_is_no_delivery_evidence():
    speeds = {40: "SPEED 2", 60: "SPEED 3", 80: "SPEED 4"}
    state, t = echo_sensor(speeds)
    out = ff.assess(state, E, now_ts=t)
    assert out["status"] == "echo" and out["reason"] == "follows_command"
    assert out["delivered"] is None
    assert out["acknowledged"] is True
    assert ff.delivered(state, E, t) is None and ff.activity(state, E, t) is None


def test_numeric_echo_is_no_delivery_evidence():
    state, t = echo_sensor({}, numeric=True)
    out = ff.assess(state, E, now_ts=t)
    assert out["status"] == "echo" and out["delivered"] is None


def on_change(state, t, level, value, *, lag=20.0, mode="heat", gap=900):
    """One command followed by a single on-change report ``lag`` s later."""
    ff.observe(
        state,
        E,
        source=SRC,
        value=value,
        reported_ts=t + lag,
        now_ts=t + max(lag, 0) + 30,
        mode=mode,
        level=level,
        command_ts=t,
        context="active",
    )
    return t + gap


def test_consistent_but_diverging_inverter_is_no_echo():
    """18/31/47 % for 20/40/60 %: one value per level, but not the command."""
    state, t = {}, T0
    for k in range(12):
        level = (20, 40, 60)[k % 3]
        t = on_change(state, t, level, str({20: 18, 40: 31, 60: 47}[level]))
    out = ff.assess(state, E, now_ts=t)
    assert out["status"] != "echo"
    # An exact affine code of the command (here a step number) is an echo.
    state, t = {}, T0
    for k in range(12):
        level = (20, 40, 60)[k % 3]
        t = on_change(state, t, level, str(level // 20), lag=0.5)
    assert ff.assess(state, E, now_ts=t)["status"] == "echo"


def test_inconsistent_or_spontaneous_values_are_no_echo():
    speeds = {20: "speed 1", 40: "speed 2", 60: "speed 3"}
    # The same command once answered with another value.
    state, t = {}, T0
    for k in range(9):
        level = (20, 40, 60)[k % 3]
        t = on_change(state, t, level, "speed 3" if k == 4 else speeds[level], lag=1)
    assert ff.assess(state, E, now_ts=t)["status"] != "echo"
    # A change without any command is evidence of a real sensor until it decays.
    state, t = {}, T0
    for k in range(9):
        level = (20, 40, 60)[k % 3]
        t = on_change(state, t, level, speeds[level], lag=1)
    assert ff.assess(state, E, now_ts=t)["status"] == "echo"
    ff.observe(
        state,
        E,
        source=SRC,
        value="speed 1",
        reported_ts=t - 300,
        now_ts=t,
        mode="heat",
        level=60,
        context="active",
    )
    assert ff.assess(state, E, now_ts=t)["status"] != "echo"
    for k in range(ff.HISTORY * 2):
        level = (20, 40, 60)[k % 3]
        t = on_change(state, t, level, speeds[level], lag=1)
    assert ff.assess(state, E, now_ts=t)["status"] == "echo"


def test_echo_with_switch_offs_is_still_an_echo():
    """Off leaves a KNX speed report unchanged; that is no command response."""
    speeds = {20: "speed 1", 40: "speed 2", 60: "speed 3"}
    state, t = {}, T0
    for k in range(20):
        level = (20, 40, 60)[k % 3]
        if k % 4 == 3:
            # Switched off: the sensor reports its last value once more.
            ff.observe(
                state,
                E,
                source=SRC,
                value=state[E]["last"][1],
                reported_ts=t + 1,
                now_ts=t + 30,
                mode="off",
                level=level,
                command_ts=t,
            )
            t += 900
            continue
        t = on_change(state, t, level, speeds[level], lag=1)
    out = ff.assess(state, E, now_ts=t)
    assert out["status"] == "echo", (out, state[E]["echo"])


def test_real_categorical_feedback_is_measured():
    """A text feedback that lags the command and shows idle while commanded."""
    state, t = {}, T0
    words = {20: "low", 40: "mid", 100: "high"}
    for rnd in range(4):
        for level in (20, 40, 100):
            for s in range(0, 900, 30):
                demand = rnd == 1 and level == 40 and s > 300
                value = "off" if demand else words[level] if s >= 90 else "x"
                ff.observe(
                    state,
                    E,
                    source=SRC,
                    value=value if value != "x" else words[20 if level != 20 else 40],
                    reported_ts=t + s + 5,
                    now_ts=t + s + 10,
                    mode="heat",
                    level=level,
                    command_ts=t,
                    context="idle" if demand else "active",
                )
            t += 900
    out = ff.assess(state, E, now_ts=t)
    assert out["status"] == "measured", out
    assert out["actual"] == "level" and out["levels"] == [100]
    assert out["delivered"] is True


def test_constant_sensor_is_unusable_and_unavailable_is_no_feedback():
    puck = Puck()
    for _ in range(3):
        for level in (20, 40, 100):
            puck.run("heat", level, "high", 900, plateau=2.0, jitter=0.0)
    out = puck.assess()
    assert out["status"] == "unusable" and out["reason"] == "no_distinction"
    assert out["delivered"] is None
    good = calibrated()
    for value in (None, "unavailable", "unknown", ""):
        ff.observe(
            good.state,
            E,
            source=SRC,
            value=value,
            reported_ts=good.t + 30,
            now_ts=good.t + 31,
            mode="heat",
            level=100,
        )
        out = ff.assess(good.state, E, now_ts=good.t + 31)
        assert out["status"] == "unavailable" and out["delivered"] is None
        assert ff.delivered(good.state, E, good.t + 31) is None


def test_signatures_decay_to_new_behaviour():
    puck = calibrated()
    before = puck.assess()["signatures"]["40"]["q50"]
    for _ in range(6):
        puck.run("heat", 40, "high", 1200, plateau=3.4)
        puck.run("heat", 20, "high", 600)
    after = puck.assess()["signatures"]["40"]["q50"]
    assert abs(before - 2.6) < 0.1 and abs(after - 3.4) < 0.1


def test_persistence_round_trip_schema_and_source_change():
    puck = calibrated()
    state = json.loads(json.dumps(puck.state))
    assert state == puck.state and ff.valid_state(state)
    assert ff.restore(state) == state
    assert ff.assess(state, E, now_ts=puck.t + 1) == puck.assess()
    broken = deepcopy(state)
    broken[E]["schema"] = ff.SCHEMA + 1
    assert ff.restore(broken) == {} and not ff.valid_state(broken)
    junk = {E: state[E], "climate.x": {"schema": ff.SCHEMA}, 3: state[E]}
    assert ff.restore(junk) == {E: state[E]}
    assert ff.restore("x") == {} and ff.restore(None) == {}
    # A new feedback entity starts over.
    ff.observe(
        state,
        E,
        source="sensor.other",
        value="1.0",
        reported_ts=puck.t + 30,
        now_ts=puck.t + 31,
        mode="heat",
        level=40,
    )
    assert state[E]["source"] == "sensor.other" and not state[E]["states"]


# --- use in fan trials -----------------------------------------------------


def trial_unit(fan=20, room=22.0):
    return {
        "entity": E,
        "temperature": "sensor.a",
        "mode": "heat",
        "room_c": room,
        "min_c": 21.5,
        "max_c": 23.0,
        "trend": 0.0,
        "fan": fan,
        "setpoint_c": 24.0,
        "head_c": 25.5,
    }


def run_trial(delivered, settle=0):
    """``delivered``: judgement per probe tick, or a callable of the tick offset."""
    judge = delivered if callable(delivered) else lambda t: delivered
    state = {}
    fr.start(state, E, trial_unit(), to=40, outdoor=3.0, now_ts=T0, others=())
    fr.set_baseline_prediction(state, E, 22.0)
    kw = {"others": (), "power": 400}
    for t in range(0, 900, 60):
        fr.step(state, E, trial_unit(), now_ts=T0 + t, delivered=judge(t), **kw)
    assert fr.step(state, E, trial_unit(), now_ts=T0 + 900, **kw) == "probe"
    fr.step(state, E, trial_unit(40), now_ts=T0 + 960, delivered=None, **kw)
    fr.set_counterfactual(state, E, 21.95)
    commands = []
    for t in range(1020, 2820, 60):
        commands.append(
            fr.step(
                state,
                E,
                trial_unit(40, 22.1),
                now_ts=T0 + t,
                delivered=None if t - 960 < settle else judge(t),
                power=500,
                others=(),
            )
        )
    return state, [c for c in commands if c]


def test_trial_not_counted_when_probe_not_delivered():
    state, commands = run_trial(False)
    assert commands == ["return"]
    last = state[E]["last"]
    assert last["outcome"] == "not_delivered" and last["reason"] == "fan_feedback"
    assert not state[E]["results"]
    assert fr.valid_state(state)


def test_trial_counted_when_delivered_and_unchanged_without_evidence():
    delivered, _ = run_trial(True)
    blind, _ = run_trial(None)
    assert delivered[E]["last"]["outcome"] == "completed"
    assert delivered[E]["last"]["delivered"] is True
    assert delivered[E]["results"] == blind[E]["results"]
    # Without evidence the trial is exactly as before.
    assert "delivered" not in blind[E]["last"]
    assert blind[E]["results"]["20>40"]["0"][0] == 1


def test_delivery_needs_enough_judged_ticks_and_a_clear_majority():
    # Judged only after the settle time and in active heating (None otherwise):
    # too few judged ticks give no judgement at all.
    few, _ = run_trial(lambda t: False if t > 2700 else None)
    assert few[E]["last"]["outcome"] == "completed"
    assert "delivered" not in few[E]["last"]
    # Not delivered needs at least two thirds of the judged ticks.
    split, _ = run_trial(lambda t: (t // 60) % 2 == 0)
    assert split[E]["last"]["outcome"] == "completed"
    # A tie records no delivery.
    assert "delivered" not in split[E]["last"]
    mostly, _ = run_trial(lambda t: (t // 60) % 4 != 0)
    assert mostly[E]["last"]["delivered"] is True
    clear, _ = run_trial(lambda t: (t // 60) % 4 == 0)
    assert clear[E]["last"]["outcome"] == "not_delivered"


def test_corrupt_delivery_record_is_dropped_on_restore():
    state, _ = run_trial(None)
    fr.start(state, E, trial_unit(), to=40, outdoor=3.0, now_ts=T0 + 9e4, others=())
    state[E]["trial"]["delivery"] = ["x", 1]
    assert not fr.valid_state(state) and fr.restore(state) == {}
    state[E]["trial"]["delivery"] = [2, 1]
    assert fr.valid_state(state)


# --- activity evidence for device response -----------------------------------


def response_result(fan_active=None):
    unit = {
        "entity": E,
        "temperature": "sensor.a",
        "mode": "heat",
        "setpoint_c": 24.0,
        "fan": 20,
        "room_c": 22.0,
        "head_c": 24.0,
        "head_ts": T0,
        "reported_ts": T0,
    }
    if fan_active is not None:
        unit["fan_active"] = fan_active
    return {
        "origin": {"ts": T0, "units": [unit]},
        "actions": [{"mode": "heat", "setpoint_c": 24.0, "fan": 20}],
        "elapsed_s": 900,
        "deltas": [0.05],
        "prediction": {"rooms_c": [22.0]},
    }


def test_device_response_records_activity_only_when_present():
    plain, active = {}, {}
    for k in range(4):
        dr.observe(plain, response_result())
        dr.observe(active, response_result(k != 3))
    assert "activity" not in plain[E]
    assert dr.valid_state(active) and dr.valid_state(plain)
    summary = dr.summary(active, E)
    assert summary["activity"]["active"] > summary["activity"]["idle"] > 0
    assert "activity" not in dr.summary(plain, E)
    # The learned response itself is unchanged by the extra observation.
    stripped = deepcopy(active)
    del stripped[E]["activity"]
    assert stripped == plain
