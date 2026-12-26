"""The planner uses a validated device response. Unvalidated devices stay identical."""

from copy import deepcopy
import random

import pytest

from custom_components.climatiq.core import device_response as dr
from custom_components.climatiq.core import mpc_learning, mpc_policy
from custom_components.climatiq.mpc import _can_lower, _room_plans, _setpoint_options

from integration_tests.test_mpc_device_response import A, plant, run

SLOTS = [{"price": 0.3, "solar_kw": 0, "flat": True, "outdoor_c": 5.0}] * 8


@pytest.fixture(scope="module")
def validated():
    state = {}
    plant(state, random.Random(7), 200)
    assert dr.status(state, A) == "validated"
    return state


def synthetic_base(state, frame, actions):
    """The base model of the synthetic dead-band plant: right up to the kink."""
    rooms = []
    for u, a in zip(frame["units"], actions, strict=True):
        t = u["room_c"]
        delta = -0.06 * (t - 20.5)
        if a["mode"] == "heat":
            delta += 0.04 * (a["setpoint_c"] - (t + 2) - 1)
        rooms.append(t + max(-0.65, min(0.65, delta)))
    return {"rooms_c": rooms, "power_w": 400.0, "confidence": 0.9}


def frame_for(room, setpoint, options=(), targets=None, trend=0.0):
    unit = {
        "entity": A,
        "temperature": "sensor.a",
        "mode": "heat",
        "room_c": room,
        "trend": trend,
        "fan": 20,
        "setpoint_c": setpoint,
        "min_c": 21.5,
        "max_c": 23.0,
        "target_c": 22.25,
        "step_c": 0.5,
        "device_min_c": 16,
        "device_max_c": 30,
        "options": list(options),
    }
    if targets:
        unit["response_targets"] = targets
    return {"ts": 1.7e9, "power_w": 400.0, "outdoor_c": 5.0, "units": [unit]}


def offered(state, room, setpoint, trend=0.0, *, head=None):
    unit = frame_for(room, setpoint, trend=trend)["units"][0]
    profile = {"step_c": 0.5, "device_min_c": 16, "device_max_c": 30}
    targets = dr.targets(state, A, room, 20, low=16, high=30, step=0.5, origin=16)
    theta = dr.threshold(state, A)
    lower = _can_lower(setpoint, room + 2 if head is None else head, theta)
    options, offered = _setpoint_options(unit, profile, lower, False, targets)
    return unit, options, offered


def test_unvalidated_response_plans_identically():
    collecting = {}
    run(collecting, A, 30)
    assert dr.status(collecting, A) == "collecting"
    for state in ({}, collecting, {"climate.other": {"x": 1}}):
        assert dr.wrap(state, synthetic_base) is synthetic_base
        assert (
            dr.targets(state, A, 21.0, 20, low=16, high=30, step=0.5, origin=16) == {}
        )
        assert dr.threshold(state, A) is None
    frame = frame_for(21.2, 24.0, [{"setpoint_c": 24.5}])
    reference = mpc_policy.plan(
        {}, deepcopy(frame), SLOTS, None, predictor=synthetic_base, hours=2
    )
    wrapped = dr.wrap(collecting, synthetic_base)
    again = mpc_policy.plan(
        {}, deepcopy(frame), SLOTS, None, predictor=wrapped, hours=2
    )
    assert again == reference
    # The real joint model as well, with its own prior.
    plain = mpc_policy.plan({}, deepcopy(frame), SLOTS, None, hours=2)
    assert plain == mpc_policy.plan(
        {},
        deepcopy(frame),
        SLOTS,
        None,
        predictor=dr.wrap(collecting, mpc_learning.predict),
        hours=2,
    )


def test_wrapped_predictor_adds_residual_per_step(validated):
    frame = frame_for(21.0, 26.0)
    actions = frame["units"]
    base = synthetic_base({}, frame, actions)["rooms_c"][0]
    corrected = dr.wrap(validated, synthetic_base)({}, frame, actions)["rooms_c"][0]
    assert corrected - base == pytest.approx(dr.residual(validated, A, 26.0, 21.0, 20))
    assert corrected > base
    # Switching on is outside the learned quarters and is not corrected.
    off = deepcopy(frame)
    off["units"][0]["mode"] = "off"
    assert (
        dr.wrap(validated, synthetic_base)({}, off, actions)["rooms_c"][0]
        == (synthetic_base({}, off, actions)["rooms_c"][0])
    )
    # Two heads on one probe average their corrections, as the base model does.
    pair = deepcopy(frame)
    pair["units"].append({**pair["units"][0], "entity": "climate.b"})
    rooms = dr.wrap(validated, synthetic_base)({}, pair, pair["units"])["rooms_c"]
    plain = synthetic_base({}, pair, pair["units"])["rooms_c"]
    assert rooms[0] == rooms[1]
    assert rooms[0] - plain[0] == pytest.approx((corrected - base) / 2)


def test_jump_bounded_by_device_grid_and_range(validated):
    theta = dr.threshold(validated, A)
    assert abs(theta - 1.0) <= 0.25
    offset = dr.offset(validated, A, 20)
    top = 21.0 + offset + validated[A]["range"][1]
    targets = dr.targets(validated, A, 21.0, 20, low=16, high=30, step=0.5, origin=16)
    assert set(targets) == {"hold", "gentle", "strong"}
    assert targets["hold"] < targets["gentle"] < targets["strong"] <= top
    assert all((v - 16) % 0.5 == 0 for v in targets.values())
    # Hold sits just below the threshold.
    assert dr.drive(validated, A, targets["hold"], 21.0, 20) < theta
    assert dr.drive(validated, A, targets["hold"] + 0.5, 21.0, 20) >= theta
    # Consumption first: the lowest setting that reaches each learned rate,
    # or the highest trained setting when none does.
    highest = (top - 16) // 0.5 * 0.5 + 16
    for name, rate in (("gentle", dr.GENTLE_K), ("strong", dr.STRONG_K)):
        value = targets[name]
        if dr.residual(validated, A, value, 21.0, 20) < rate:
            assert name == "strong" and value == highest
            continue
        below = value - 0.5
        assert (
            dr.drive(validated, A, below, 21.0, 20) <= theta
            or dr.residual(validated, A, below, 21.0, 20) < rate
        )
    # A rate the trained range cannot reach: gentle takes the lowest heating
    # setting and strong the highest trained one, never the device maximum.
    weak = deepcopy(validated)
    best = dr._best(weak[A])
    weak[A]["fits"][best]["w"] = [0.0, 0.0, 0.001]
    capped = dr.targets(weak, A, 21.0, 20, low=16, high=30, step=0.5, origin=16)
    assert capped["gentle"] == capped["hold"] + 0.5
    assert capped["strong"] == highest and capped["strong"] < 30
    assert dr.ceiling(weak, A, 21.0, 20) == pytest.approx(top)
    assert dr.ceiling({}, A, 21.0, 20) is None
    # The device range only bounds from outside, on its own grid.
    coarse = dr.targets(validated, A, 21.0, 20, low=17, high=25, step=1, origin=17)
    assert all((v - 17) % 1 == 0 and 17 <= v <= min(25, top) for v in coarse.values())
    narrow = dr.targets(validated, A, 21.0, 20, low=16, high=24.5, step=0.5, origin=16)
    assert max(narrow.values()) <= 24.5
    cold = dr.targets(validated, A, 10.0, 20, low=17, high=30, step=1, origin=17)
    assert cold == {"hold": 17}
    hot = dr.targets(validated, A, 28.0, 20, low=16, high=30, step=0.5, origin=16)
    assert hot == {"hold": 30}
    # The policy accepts only offered, in-range jumps.
    unit = frame_for(21.0, 22.0, targets=targets)["units"][0]
    assert mpc_policy._valid_change(unit, {"setpoint_c": targets["strong"]})
    assert not mpc_policy._valid_change(unit, {"setpoint_c": targets["strong"] + 0.5})
    assert not mpc_policy._valid_change(
        {**unit, "response_targets": {"strong": 31}}, {"setpoint_c": 31}
    )


def test_trained_range_is_robust_and_decays(validated):
    from integration_tests.test_mpc_device_response import quarter

    state = deepcopy(validated)
    low, high = state[A]["range"]

    def heat(drive, ts):
        room = 21.0
        dr.observe(
            state,
            quarter(
                ts,
                [
                    (
                        dict(
                            entity=A,
                            setpoint=room + 2 + drive,
                            fan=20,
                            room=room,
                            head=room + 2,
                        ),
                        0.0,
                        0.0,
                    )
                ],
            ),
        )

    # One manual 30 °C quarter barely moves the bound.
    heat(7.0, 1e9)
    assert state[A]["range"][1] - high <= 0.1
    edge = 21.0 + dr.offset(state, A, 20) + state[A]["range"][1]
    assert dr.residual(state, A, 30.0, 21.0, 20) == pytest.approx(
        dr.residual(state, A, edge, 21.0, 20)
    )
    # Sustained operation there extends it.
    for k in range(40):
        heat(5.0, 1e9 + 900 * (k + 1))
    assert state[A]["range"][1] > 4.5
    # And it fades again once operation stays lower.
    extended = state[A]["range"][1]
    for k in range(300):
        heat(0.5, 2e9 + 900 * k)
    assert state[A]["range"][1] < extended - 1
    assert state[A]["range"][0] <= state[A]["range"][1]


def test_adapter_rejects_jump_not_in_options(validated):
    targets = dr.targets(validated, A, 21.0, 20, low=16, high=30, step=0.5, origin=16)
    frame = frame_for(21.0, 22.0, [{"setpoint_c": 22.5}], targets)
    unit = frame["units"][0]
    unit["options"].append({"setpoint_c": targets["strong"]})
    path = mpc_policy._Path(frame)
    moves = [c for _, c in mpc_policy._moves(path, frame["units"]) if c]
    assert {"setpoint_c": targets["strong"]} in moves
    assert all(
        abs(c["setpoint_c"] - 22.0) in (0.5, 1) or c["setpoint_c"] in targets.values()
        for c in moves
    )
    # Without the offer, the same jump is never generated.
    bare = frame_for(21.0, 22.0, [{"setpoint_c": 22.5}])
    moves = [
        c for _, c in mpc_policy._moves(mpc_policy._Path(bare), bare["units"]) if c
    ]
    assert moves == [{"setpoint_c": 22.5}]
    coarse = [c for _, c in mpc_policy._moves(path, frame["units"], coarse=True) if c]
    assert {"setpoint_c": targets["hold"]} in coarse
    # Hours later in the beam, never a lower target than the current setting:
    # can_lower was only checked for the measured state.
    later = deepcopy(path)
    later.frame["units"][0]["setpoint_c"] = targets["strong"]
    coarse = [
        c["setpoint_c"]
        for _, c in mpc_policy._moves(later, frame["units"], coarse=True)
        if "setpoint_c" in c
    ]
    assert targets["hold"] not in coarse and targets["gentle"] not in coarse


def test_can_lower_uses_learned_threshold_with_fallback(validated):
    # Fallback: stop once the setpoint is 1 K below the unit's reading.
    assert _can_lower(22.5, 23.0, None) and not _can_lower(22.0, 23.0, None)
    assert _can_lower(22.0, None, None) and _can_lower(22.0, None, 1.0)
    # Learned: the unit starts heating theta above its reading, keep 1 K below that.
    assert not _can_lower(23.0, 23.0, 1.0) and _can_lower(23.5, 23.0, 1.0)
    assert _can_lower(22.0, 23.0, -0.5)
    # In the adapter options, a lower step disappears at the learned limit.
    unit, options, _ = offered(validated, 22.6, 23.0, head=23.0)
    assert {"setpoint_c": 22.5} not in options
    unit, options, _ = offered({}, 22.6, 23.0, head=23.0)
    assert {"setpoint_c": 22.5} in options


def test_jumps_to_response_target_then_holds(validated):
    room, setpoint, trend = 21.0, 22.0, 0.0
    moves = []
    for _ in range(24):
        unit, options, targets = offered(validated, room, setpoint, trend)
        frame = frame_for(room, setpoint, options, targets, trend)
        result = mpc_policy.plan(
            {},
            frame,
            SLOTS,
            None,
            predictor=dr.wrap(validated, synthetic_base),
            hours=2,
        )
        if result["change"]:
            setpoint = result["change"]["setpoint_c"]
        moves.append(setpoint)
        drive = setpoint - (room + 2)
        delta = -0.06 * (room - 20.5) + 0.15 * max(0.0, drive - 1)
        room, trend = room + delta, delta
    first = dr.targets(validated, A, 21.0, 20, low=16, high=30, step=0.5, origin=16)
    assert moves[0] in (first["gentle"], first["strong"])
    assert moves[0] - 22.0 > 1
    # Settled near the middle on one setpoint, without creeping steps.
    assert 21.5 <= room <= 23.0 and abs(room - 22.25) < 0.4
    assert len(set(moves[-12:])) == 1


# Closed loop: a dead-band unit whose output also lags its setpoint.
OUTDOOR, LOSS, GAIN, OFFSET, THETA, LAG = 5.0, 0.0044, 0.10, 2.0, 1.0, 6
LOW, HIGH = 21.5, 23.0
MIDDLE = (LOW + HIGH) / 2


class DeadbandPlant:
    def __init__(self, room=21.6, lag=LAG):
        self.room, self.output, self.ts, self.lag = room, 0.0, 1.7e9, lag
        self.history = [room] * 4

    def tick(self, setpoint):
        """Five minutes. Heat only once the setpoint clears head + THETA."""
        demand = GAIN * max(0.0, setpoint - (self.room + OFFSET) - THETA)
        self.output += (demand - self.output) / (self.lag * 3)
        self.room += (self.output - LOSS * (self.room - OUTDOOR)) / 3
        self.ts += 300
        self.history = [*self.history[1:], self.room]

    def frame(self, setpoint):
        return {
            "ts": self.ts,
            "outdoor_c": OUTDOOR,
            "power_w": 250 + 2500 * self.output,
            "power_fresh": True,
            "units": [
                {
                    "entity": A,
                    "temperature": "sensor.a",
                    "mode": "heat",
                    "setpoint_c": setpoint,
                    "fan": 20,
                    "quiet": False,
                    "room_c": round(self.room, 2),
                    "trend": max(-1.5, min(1.5, self.history[-1] - self.history[0])),
                    "reported_ts": self.ts,
                    "head_c": round(self.room + OFFSET, 1),
                    "head_ts": self.ts,
                    "air_k_h": 0,
                    "air_source": "",
                }
            ],
        }


@pytest.fixture(scope="module")
def trained():
    """Open-loop operation trains the joint model and the device response."""
    rng = random.Random(5)
    model, response, unit = {}, {}, DeadbandPlant()
    for _ in range(120):
        setpoint = rng.choice([22 + i / 2 for i in range(13)])
        for _ in range(rng.randint(6, 16) * 3):
            if result := mpc_learning.observe(model, unit.frame(setpoint)):
                dr.observe(response, result)
            unit.tick(setpoint)
    assert dr.status(response, A) == "validated"
    return model, response


def closed_loop(model, response, hours=12, lag=LAG):
    """The live pipeline per quarter: options, plan, one command, keep learning."""
    model, response = deepcopy(model), deepcopy(response)
    unit, setpoint, rooms, setpoints = DeadbandPlant(lag=lag), 24.0, [], []
    energy, ceilings = 0.0, []
    for _ in range(hours * 4):
        frame = unit.frame(setpoint)
        room = frame["units"][0]
        room.update(
            min_c=LOW,
            max_c=HIGH,
            target_c=MIDDLE,
            step_c=0.5,
            device_min_c=16,
            device_max_c=30,
        )
        targets = dr.targets(
            response, A, room["room_c"], 20, low=16, high=30, step=0.5, origin=16
        )
        lower = _can_lower(setpoint, room["head_c"], dr.threshold(response, A))
        limit = dr.ceiling(response, A, room["room_c"], 20)
        room["options"], offered = _setpoint_options(
            room, room, lower, False, targets, limit
        )
        if offered:
            room["response_targets"] = offered
        plan = mpc_policy.plan(
            model,
            frame,
            SLOTS,
            None,
            predictor=dr.wrap(response, mpc_learning.predict),
            hours=2,
        )
        if plan["change"]:
            if limit is not None and plan["change"]["setpoint_c"] > setpoint:
                # Every raise stays inside the drives trained at that moment.
                ceilings.append((plan["change"]["setpoint_c"], limit))
            setpoint = plan["change"]["setpoint_c"]
        for _ in range(3):
            if result := mpc_learning.observe(model, unit.frame(setpoint)):
                dr.observe(response, result)
            energy += unit.frame(setpoint)["power_w"] * 300 / 3.6e6
            unit.tick(setpoint)
        rooms.append(unit.room)
        setpoints.append(setpoint)
    return rooms, setpoints, energy, ceilings


def creep(setpoints):
    """Longest run of setpoint changes in the same direction."""
    longest = current = 0
    direction = 0
    for before, after in zip(setpoints, setpoints[1:]):
        if after == before:
            continue
        sign = 1 if after > before else -1
        current = current + 1 if sign == direction else 1
        direction = sign
        longest = max(longest, current)
    return longest


def jumps(setpoints):
    return sum(abs(b - a) > 1 for a, b in zip(setpoints, setpoints[1:]))


def test_deadband_plant_closed_loop_no_limit_cycle(trained):
    model, response = trained
    rooms, setpoints, energy, ceilings = closed_loop(model, response)
    settled, steps = rooms[12:], setpoints[12:]
    spread = max(settled) - min(settled)
    assert spread <= 0.6, (spread, setpoints)
    assert creep(steps) <= 2, setpoints
    assert LOW <= min(settled) and max(settled) <= HIGH
    assert abs(sum(settled) / len(settled) - MIDDLE) <= 0.25
    # Within the trained drives, few jumps, and no extra consumption.
    assert all(setpoint <= ceiling + 1e-9 for setpoint, ceiling in ceilings), ceilings
    assert jumps(setpoints) <= 8, setpoints
    # Without the learned response, the same planner and model cycle.
    plain_rooms, plain_setpoints, plain_energy, _ = closed_loop(model, {})
    plain = plain_rooms[12:]
    assert max(plain) - min(plain) >= spread + 0.3, (spread, max(plain) - min(plain))
    assert creep(plain_setpoints[12:]) > 2
    assert energy <= plain_energy, (energy, plain_energy)


@pytest.mark.parametrize("lag", [3, 9])
def test_closed_loop_tolerates_a_different_plant_lag(trained, lag):
    model, response = trained
    rooms, setpoints, _, ceilings = closed_loop(model, response, lag=lag)
    settled = rooms[12:]
    assert max(settled) - min(settled) <= 0.6, (lag, setpoints)
    assert LOW <= min(settled) and max(settled) <= HIGH
    assert all(setpoint <= ceiling + 1e-9 for setpoint, ceiling in ceilings)
    assert jumps(setpoints) <= 8


def test_residual_never_extrapolates_beyond_trained_drives(validated):
    low, high = validated[A]["range"]
    assert low < dr.threshold(validated, A) < high
    offset = dr.offset(validated, A, 20)
    edge = dr.residual(validated, A, 21.0 + offset + low, 21.0, 20)
    assert dr.residual(validated, A, 16.0, 40.0, 20) == pytest.approx(edge)
    top = dr.residual(validated, A, 21.0 + offset + high, 21.0, 20)
    assert dr.residual(validated, A, 30.0, 5.0, 20) == pytest.approx(top)
    # A state stored before the range existed waits for one more quarter.
    legacy = deepcopy(validated)
    del legacy[A]["range"]
    assert dr.valid_state(legacy) and dr.status(legacy, A) == "validated"
    assert dr.residual(legacy, A, 25.0, 21.0, 20) == 0.0
    assert dr.wrap(legacy, synthetic_base) is not synthetic_base


def test_room_plans_trace_drive_and_targets(validated):
    targets = dr.targets(validated, A, 21.0, 20, low=16, high=30, step=0.5, origin=16)
    frame = frame_for(21.0, 22.0, targets=targets)
    plan = {
        "steps": [{"index": 0, "change": {"setpoint_c": targets["strong"]}}]
        + [{"index": None, "change": {}}] * 7,
        "rooms_c": [[21.0 + 0.1 * (k + 1)] for k in range(8)],
    }
    trace = _room_plans(frame, plan, validated)[A]
    assert trace["drive_k"][0] == round(targets["strong"] - 21.0 - 2, 2)
    assert trace["drive_k"][1] == round(targets["strong"] - 21.1 - 2, 2)
    assert trace["response_targets"] == targets
    assert trace["response_targets_used"] == ["strong"]
    assert "drive_k" not in _room_plans(frame, plan)[A]


def test_shared_probe_averages_with_unvalidated_sibling(validated):
    """Intended: the joint model predicts one temperature per probe.

    A validated head's correction is shared by every head on that probe; an
    unvalidated sibling contributes zero, so it halves the effect of two heads.
    """
    frame = frame_for(21.0, 26.0)
    sibling = {**frame["units"][0], "entity": "climate.b", "setpoint_c": 22.0}
    frame["units"].append(sibling)
    actions = frame["units"]
    alone = dr.residual(validated, A, 26.0, 21.0, 20)
    rooms = dr.wrap(validated, synthetic_base)({}, frame, actions)["rooms_c"]
    plain = synthetic_base({}, frame, actions)["rooms_c"]
    assert rooms[0] == pytest.approx(plain[0] + alone / 2)
    assert rooms[1] == pytest.approx(plain[1] + alone / 2)
    # On its own probe the sibling is untouched.
    sibling["temperature"] = "sensor.b"
    rooms = dr.wrap(validated, synthetic_base)({}, frame, actions)["rooms_c"]
    assert rooms[1] == synthetic_base({}, frame, actions)["rooms_c"][1]


def test_planning_time_with_four_validated_units(validated, monkeypatch):
    import time

    from custom_components.climatiq.core import response_score

    names = [f"climate.{c}" for c in "abcd"]
    learned = {name: {**validated[A], "source": f"sensor.{name[8:]}"} for name in names}
    units = []
    for k, name in enumerate(names):
        room = 21.0 + 0.3 * k
        targets = dr.targets(
            learned, name, room, 20, low=16, high=30, step=0.5, origin=16
        )
        unit = {
            **frame_for(room, 23.0)["units"][0],
            "entity": name,
            "temperature": f"sensor.{name[8:]}",
        }
        unit["options"], offered = _setpoint_options(unit, unit, True, False, targets)
        unit["response_targets"] = offered
        units.append(unit)
    frame = {"ts": 1.7e9, "power_w": 400.0, "outdoor_c": 5.0, "units": units}
    # The widest search: a validated day horizon keeps five paths per hour.
    monkeypatch.setattr(
        response_score, "day_accuracy", lambda *_: {"day_horizon_reason": "validated"}
    )
    slots = SLOTS * 12
    started = time.monotonic()
    result = mpc_policy.plan(
        {}, frame, slots, None, predictor=dr.wrap(learned, mpc_learning.predict)
    )
    elapsed = time.monotonic() - started
    print(f"four validated units: {elapsed:.3f} s, {result['evaluations']} evaluations")
    # The hourly extension has its own budget; the two-hour plan always completes.
    assert result["horizon_hours"] in (2, 24)
    assert elapsed < 0.85 and "horizon_fallback" not in result


def test_raise_steps_stop_at_trained_ceiling(validated):
    unit = frame_for(21.0, 26.0)["units"][0]
    profile = {"step_c": 0.5, "device_min_c": 16, "device_max_c": 30}
    limit = dr.ceiling(validated, A, 21.0, 20)
    options, _ = _setpoint_options(unit, profile, True, False, {}, limit)
    assert ({"setpoint_c": 26.5} in options) == (26.5 <= limit)
    options, _ = _setpoint_options(
        {**unit, "setpoint_c": 30.0 - 0.5}, profile, True, False, {}, limit
    )
    assert options == []
    # Without a validated response only the device range applies.
    options, _ = _setpoint_options(
        {**unit, "setpoint_c": 29.5}, profile, True, False, {}
    )
    assert options == [{"setpoint_c": 30.0}]
