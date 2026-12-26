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
    targets = dr.targets(validated, A, 21.0, 20, low=16, high=30, step=0.5, origin=16)
    assert set(targets) == {"hold", "gentle", "strong"}
    assert targets["hold"] < targets["gentle"] < targets["strong"]
    assert all((v - 16) % 0.5 == 0 for v in targets.values())
    # Hold sits just below the threshold, both heating points above it.
    assert dr.drive(validated, A, targets["hold"], 21.0, 20) < theta
    assert dr.drive(validated, A, targets["hold"] + 0.5, 21.0, 20) >= theta
    assert dr.drive(validated, A, targets["gentle"], 21.0, 20) > theta
    # A whole-degree grid from an odd minimum, clipped to the device range.
    coarse = dr.targets(validated, A, 21.0, 20, low=17, high=25, step=1, origin=17)
    assert all((v - 17) % 1 == 0 and 17 <= v <= 25 for v in coarse.values())
    assert coarse["strong"] == 25
    cold = dr.targets(validated, A, 10.0, 20, low=17, high=30, step=1, origin=17)
    assert cold["hold"] == 17
    hot = dr.targets(validated, A, 28.0, 20, low=16, high=30, step=0.5, origin=16)
    assert set(hot.values()) == {30}
    # The policy accepts only offered, in-range jumps.
    unit = frame_for(21.0, 22.0, targets=targets)["units"][0]
    assert mpc_policy._valid_change(unit, {"setpoint_c": targets["strong"]})
    assert not mpc_policy._valid_change(unit, {"setpoint_c": targets["strong"] + 0.5})
    assert not mpc_policy._valid_change(
        {**unit, "response_targets": {"strong": 31}}, {"setpoint_c": 31}
    )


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
    def __init__(self, room=21.6):
        self.room, self.output, self.ts = room, 0.0, 1.7e9
        self.history = [room] * 4

    def tick(self, setpoint):
        """Five minutes. Heat only once the setpoint clears head + THETA."""
        demand = GAIN * max(0.0, setpoint - (self.room + OFFSET) - THETA)
        self.output += (demand - self.output) / (LAG * 3)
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


def closed_loop(model, response, hours=12):
    """The live pipeline per quarter: options, plan, one command, keep learning."""
    model, response = deepcopy(model), deepcopy(response)
    unit, setpoint, rooms, setpoints = DeadbandPlant(), 24.0, [], []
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
        room["options"], offered = _setpoint_options(room, room, lower, False, targets)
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
            setpoint = plan["change"]["setpoint_c"]
        for _ in range(3):
            if result := mpc_learning.observe(model, unit.frame(setpoint)):
                dr.observe(response, result)
            unit.tick(setpoint)
        rooms.append(unit.room)
        setpoints.append(setpoint)
    return rooms, setpoints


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


def test_deadband_plant_closed_loop_no_limit_cycle(trained):
    model, response = trained
    rooms, setpoints = closed_loop(model, response)
    settled, steps = rooms[12:], setpoints[12:]
    spread = max(settled) - min(settled)
    assert spread <= 0.6, (spread, setpoints)
    assert creep(steps) <= 2, setpoints
    assert LOW <= min(settled) and max(settled) <= HIGH
    assert abs(sum(settled) / len(settled) - MIDDLE) <= 0.25
    # Without the learned response, the same planner and model cycle.
    plain_rooms, plain_setpoints = closed_loop(model, {})
    plain = plain_rooms[12:]
    assert max(plain) - min(plain) >= spread + 0.3, (spread, max(plain) - min(plain))
    assert creep(plain_setpoints[12:]) > 2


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
