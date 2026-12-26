"""Per-device head offset and dead-band threshold, learned from MPC residuals."""

import json
import random

from custom_components.climatiq.core import device_response as dr

A, B = "climate.a", "climate.b"


def unit(
    entity, setpoint, fan, room, head, *, mode="heat", ts=0.0, head_age=60, room_age=30
):
    return {
        "entity": entity,
        "temperature": "sensor." + entity.split(".")[1],
        "mode": mode,
        "setpoint_c": setpoint,
        "fan": fan,
        "quiet": False,
        "room_c": room,
        "trend": 0.0,
        "reported_ts": ts - room_age,
        "head_c": head,
        "head_ts": ts - head_age if head is not None else None,
    }


def quarter(ts, rows):
    """rows: (unit kwargs, actual delta, base-predicted delta)."""
    units = [unit(**kw, ts=ts) for kw, _, _ in rows]
    return {
        "origin": {"ts": ts, "units": units},
        "elapsed_s": 900,
        "actions": [dict(u) for u in units],
        "prediction": {
            "rooms_c": [u["room_c"] + base for u, (_, _, base) in zip(units, rows)]
        },
        "deltas": [actual for _, actual, _ in rows],
        "power_w": None,
    }


def run(state, entity, n, *, setpoint=22.0, fan=20, offset=2.0, ts=0.0, **kw):
    """n consecutive stable quarters whose base prediction is exact."""
    for i in range(n):
        room = 21.0
        dr.observe(
            state,
            quarter(
                ts + 900 * i,
                [
                    (
                        dict(
                            entity=entity,
                            setpoint=setpoint,
                            fan=fan,
                            room=room,
                            head=room + offset,
                            **kw,
                        ),
                        0.0,
                        0.0,
                    )
                ],
            ),
        )
    return ts + 900 * n


def plant(state, rng, blocks, *, kind="deadband", setpoint=None, ts=0.0, noise=0.02):
    """Head reads room + offset. Rate follows the unit's own probe."""
    room = 21.0
    history = []
    for _ in range(blocks):
        target = (
            setpoint(room) if setpoint else rng.choice([21 + i / 2 for i in range(11)])
        )
        for _ in range(4):
            leak = -0.06 * (room - 20.5)
            if kind in ("deadband", "hinge_line"):
                head = room + 2 + rng.gauss(0, 0.05)
                drive = target - (room + 2)
                actual = leak + 0.15 * max(0.0, drive - 1) + rng.gauss(0, 0.01)
                if kind == "deadband":
                    base = leak + 0.04 * (drive - 1)
                else:
                    # A straight line through the hinge, 0.05 K off at the kink.
                    base = leak + 0.06 * drive - 0.01
            else:
                head = room + rng.gauss(0, 0.05)
                actual = leak + 0.05 * (target - room) + rng.gauss(0, noise)
                base = leak + 0.05 * (target - room)
                if kind == "linear_error":
                    # Wrong slope and bias, but no kink anywhere.
                    base = leak + 0.02 * (target - room) + 0.03
            dr.observe(
                state,
                quarter(
                    ts,
                    [
                        (
                            dict(
                                entity=A,
                                setpoint=target,
                                fan=20,
                                room=round(room, 2),
                                head=round(head, 2),
                            ),
                            actual,
                            base,
                        )
                    ],
                ),
            )
            history.append(dr.status(state, A))
            room += actual
            ts += 900
    return history


def test_offset_learned_per_fan_bin_and_neutral_when_unseen():
    state = {}
    assert dr.offset(state, A, 20) == 0.0
    ts = run(state, A, 40, fan=20, offset=2.0)
    # The first two quarters lack 30 minutes of settled settings.
    assert dr.summary(state, A)["offset_by_fan"] == {"20": [2.0, 38]}
    assert abs(dr.offset(state, A, 20) - 2.0) < 1e-6
    # Unproven bins borrow the nearest proven one.
    ts = run(state, A, 12, fan=80, offset=0.5, ts=ts + 3600)
    assert abs(dr.offset(state, A, 80) - 2.0) < 1e-6
    assert abs(dr.offset(state, A, 60) - 2.0) < 1e-6
    assert dr.summary(state, A)["offset_by_fan"] == {"20": [2.0, 38]}
    # Stale head, missing head and quarters off do not count.
    before = json.dumps(state[A]["offsets"])
    ts = run(state, A, 6, fan=20, offset=5.0, ts=ts + 3600, head_age=1200)
    ts = run(state, A, 6, fan=20, offset=5.0, ts=ts + 3600, mode="off")
    assert json.dumps(state[A]["offsets"]) == before
    assert dr.offset({}, A, 60) == 0.0
    assert dr.drive(state, A, 24.0, 21.0, 20) == 1.0


def test_threshold_recovered_from_deadband_plant():
    state = {}
    plant(state, random.Random(7), 200)
    summary = dr.summary(state, A)
    assert summary["status"] == "validated", summary
    assert abs(summary["theta"] - 1.0) <= 0.25
    assert summary["corrected_error_k"] <= 0.9 * summary["base_error_k"]
    assert abs(summary["offset_by_fan"]["20"][0] - 2.0) < 0.05
    # Drive 2.5 K above the learned offset: true residual 0.11 * 1.5.
    assert abs(dr.residual(state, A, 25.5, 21.0, 20) - 0.165) < 0.04
    assert summary["corrected_error_k"] <= 0.9 * summary["line_error_k"]
    assert summary["b"] > summary["a"]
    assert json.loads(json.dumps(state)) == state
    assert dr.valid_state(json.loads(json.dumps(state)))
    # Fits plus rolling summaries, not a window of raw quarters.
    numbers = json.dumps(state[A]).count(",") + 1
    assert numbers < 450, numbers


def test_threshold_recovered_when_base_line_misses_the_kink():
    for seed in (7, 1, 2):
        state = {}
        plant(state, random.Random(seed), 200, kind="hinge_line")
        summary = dr.summary(state, A)
        assert summary["status"] == "validated", summary
        assert abs(summary["theta"] - 1.0) <= 0.25, summary
        # r = 0.15 max(0, e - 1) - 0.06 e + 0.01, at e = 2.5 and e = -1.
        assert abs(dr.residual(state, A, 25.5, 21.0, 20) - 0.085) < 0.03
        assert abs(dr.residual(state, A, 22.0, 21.0, 20) - 0.07) < 0.03


def test_pure_linear_base_error_does_not_validate():
    for seed in (3, 4):
        state = {}
        history = plant(state, random.Random(seed), 200, kind="linear_error")
        summary = dr.summary(state, A)
        assert "validated" not in history, summary
        # A single line explains the error as well as any hinge.
        assert summary["corrected_error_k"] < 0.9 * summary["base_error_k"]
        assert summary["status"] in ("rejected", "unresolved")
        for setpoint in (21.0, 23.0, 26.0):
            assert dr.residual(state, A, setpoint, 21.0, 20) == 0.0


def test_linear_plant_residual_stays_neutral():
    state = {}
    history = plant(state, random.Random(3), 200, kind="linear")
    assert "validated" not in history
    summary = dr.summary(state, A)
    assert summary["pairs"] > 96
    assert summary["status"] in ("rejected", "collecting")
    assert abs(summary["offset_by_fan"]["20"][0]) < 0.05
    for setpoint in (21.0, 23.0, 26.0):
        assert dr.residual(state, A, setpoint, 21.0, 20) == 0.0


def test_gate_uses_pre_update_predictions_only():
    state = {}
    ts = run(state, A, 30)
    totals = state[A]["totals"]
    assert totals["n"] > 0 and totals["base"] == totals["corrected"] == 0
    miss = quarter(
        ts, [(dict(entity=A, setpoint=25.0, fan=20, room=21.0, head=23.0), 0.4, 0.1)]
    )
    dr.observe(state, miss)
    # Neither the hinges nor the line had learned anything before this quarter.
    assert state[A]["last"] == [2.0, 0.3, 0.3, 0.3]
    dr.observe(state, {**miss, "origin": {**miss["origin"], "ts": ts + 900}})
    _, base, corrected, line = state[A]["last"]
    assert base == 0.3 and 0 < corrected < 0.3 and 0 < line < 0.3
    # A missing measurement trains nothing.
    before = json.dumps(state[A]["totals"])
    dr.observe(
        state, {**miss, "origin": {**miss["origin"], "ts": ts + 1800}, "deltas": [None]}
    )
    assert json.dumps(state[A]["totals"]) == before


def test_requires_both_sides_of_threshold():
    state = {}
    history = plant(
        state,
        random.Random(11),
        200,
        setpoint=lambda room: round((room + 4.5) * 2) / 2,
    )
    assert "validated" not in history
    summary = dr.summary(state, A)
    assert summary["pairs"] >= 32 and summary["status"] == "collecting"
    assert dr.residual(state, A, 26.0, 21.0, 20) == 0.0


def test_invalid_state_resets_and_mapping_change_discards():
    state = {}
    ts = run(state, A, 30)
    assert dr.valid_state(state) and dr.valid_state({})
    for broken in (
        [],
        {A: {"schema": dr.SCHEMA}},
        {A: {**state[A], "totals": {"n": -1}}},
        {A: {**state[A], "line": {"w": [0.0], "p": [[0.01]]}}},
        {A: {**state[A], "fits": state[A]["fits"][:3]}},
        {A: {**state[A], "offsets": {"2": [-1, 2.0]}}},
    ):
        assert not dr.valid_state(broken)
    damaged = {A: {**state[A], "offsets": "x"}}
    dr.observe(
        damaged,
        quarter(
            ts,
            [(dict(entity=A, setpoint=22.0, fan=20, room=21.0, head=23.0), 0.0, 0.0)],
        ),
    )
    assert dr.valid_state(damaged) and dr.summary(damaged, A)["offset_by_fan"] == {}
    # Another room sensor for this head starts over.
    moved = quarter(
        ts, [(dict(entity=A, setpoint=22.0, fan=20, room=21.0, head=23.0), 0.0, 0.0)]
    )
    moved["origin"]["units"][0]["temperature"] = "sensor.other"
    dr.observe(state, moved)
    assert state[A]["source"] == "sensor.other"
    assert dr.offset(state, A, 20) == 0.0 and state[A]["totals"]["n"] == 0
    # Heads no longer present are dropped.
    dr.observe(
        state,
        quarter(
            ts + 900,
            [(dict(entity=B, setpoint=22.0, fan=20, room=21.0, head=21.0), 0.0, 0.0)],
        ),
    )
    assert list(state) == [B]
    assert dr.summary({}, A)["status"] == "collecting"
    assert dr.residual({}, A, 25.0, 21.0, 20) == 0.0


def test_device_states_independent():
    state = {}
    for i in range(40):
        dr.observe(
            state,
            quarter(
                900 * i,
                [
                    (
                        dict(entity=A, setpoint=22.0, fan=20, room=21.0, head=23.0),
                        0.0,
                        0.0,
                    ),
                    (
                        dict(entity=B, setpoint=21.0, fan=60, room=20.0, head=20.5),
                        0.0,
                        0.0,
                    ),
                ],
            ),
        )
    assert abs(dr.offset(state, A, 20) - 2.0) < 1e-6
    assert abs(dr.offset(state, B, 60) - 0.5) < 1e-6
    snapshot = json.dumps(state[A])
    moved = quarter(
        36000,
        [
            (dict(entity=A, setpoint=22.0, fan=20, room=21.0, head=None), 0.0, 0.0),
            (dict(entity=B, setpoint=21.0, fan=60, room=20.0, head=20.5), 0.0, 0.0),
        ],
    )
    moved["origin"]["units"][1]["temperature"] = "sensor.elsewhere"
    dr.observe(state, moved)
    assert dr.offset(state, B, 60) == 0.0
    assert json.loads(snapshot)["offsets"] == state[A]["offsets"]


def test_offset_needs_fresh_room_reading():
    state = {}
    run(state, A, 30, room_age=1200)
    assert dr.summary(state, A)["offset_by_fan"] == {}


def test_noisy_linear_plants_never_validate():
    for seed in range(6):
        for kind in ("linear", "linear_error"):
            state = {}
            history = plant(state, random.Random(seed), 200, kind=kind, noise=0.06)
            assert "validated" not in history, (seed, kind, dr.summary(state, A))
            assert dr.residual(state, A, 25.0, 21.0, 20) == 0.0


def test_threshold_on_grid_edge_is_unresolved():
    state = {}
    plant(state, random.Random(7), 200)
    assert dr.status(state, A) == "validated"
    assert dr.THETAS[0] < 0 and dr.THETAS[-1] > 3
    for edge in (0, -1):
        moved = json.loads(json.dumps(state))
        moved[A]["fits"][edge]["sq"] = 0.0
        assert dr.valid_state(moved)
        assert dr.status(moved, A) == "unresolved"
        assert dr.residual(moved, A, 25.5, 21.0, 20) == 0.0


def test_shared_room_sensor_skips_threshold_learning():
    state = {}
    for i in range(40):
        q = quarter(
            900 * i,
            [
                (dict(entity=A, setpoint=24.0, fan=20, room=21.0, head=23.0), 0.2, 0.0),
                (dict(entity=B, setpoint=24.0, fan=20, room=21.0, head=22.0), 0.2, 0.0),
            ],
        )
        for u in q["origin"]["units"]:
            u["temperature"] = "sensor.shared"
        dr.observe(state, q)
    for entity, offset in ((A, 2.0), (B, 1.0)):
        assert abs(dr.offset(state, entity, 20) - offset) < 1e-6
        assert state[entity]["totals"]["n"] == 0
        assert dr.status(state, entity) == "shared_sensor"
        assert dr.summary(state, entity)["status"] == "shared_sensor"
        assert dr.residual(state, entity, 25.0, 21.0, 20) == 0.0
    # Once the other head stops heating, the sensor is no longer shared.
    q = quarter(
        36000,
        [
            (dict(entity=A, setpoint=24.0, fan=20, room=21.0, head=23.0), 0.2, 0.0),
            (
                dict(entity=B, setpoint=24.0, fan=20, room=21.0, head=22.0, mode="off"),
                0.2,
                0.0,
            ),
        ],
    )
    for u in q["origin"]["units"]:
        u["temperature"] = "sensor.shared"
    dr.observe(state, q)
    assert state[A]["totals"]["n"] == 1 and dr.status(state, A) == "collecting"


def test_corrupt_numbers_discarded_per_device():
    state = {}
    plant(state, random.Random(7), 200)
    good = state[A]
    weightless = {**good, "totals": {**good["totals"], "weight": 0.0}}
    far = {**good, "last": [33.0, *good["last"][1:]]}
    for broken in (weightless, far):
        assert not dr.valid_state({A: broken})
        assert dr.summary({A: broken}, A)["status"] == "collecting"
        assert dr.residual({A: broken}, A, 25.0, 21.0, 20) == 0.0
    restored = dr.restore({A: good, B: weightless, "climate.c": far, 3: good})
    assert restored == {A: good}
    assert dr.restore([]) == {} and dr.restore(None) == {}
    # An extreme but admissible quarter keeps the state valid.
    extreme = {}
    for i in range(40):
        dr.observe(
            extreme,
            quarter(
                900 * i,
                [
                    (
                        dict(entity=A, setpoint=30.0, fan=20, room=5.0, head=-3.0),
                        0.5,
                        0.0,
                    )
                ],
            ),
        )
    assert dr.valid_state(extreme) and abs(extreme[A]["last"][0]) <= 20
