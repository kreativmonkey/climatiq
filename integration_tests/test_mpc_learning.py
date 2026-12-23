"""Joint response learning, temporal attribution and migration tests."""

from copy import deepcopy
from datetime import UTC, datetime
import gzip
import json

import pytest

from custom_components.climatiq.core import mpc_learning as model
from scripts.import_mpc import prepare, read_rows


def frame(ts, **changes):
    first = dict(
        entity="climate.a",
        room_c=22,
        setpoint_c=22,
        fan=40,
        mode="heat",
        trend=0,
        reported_ts=ts,
    )
    second = {**first, "entity": "climate.b", "mode": "off"}
    return dict(ts=ts, power_w=500, outdoor_c=5, units=[{**first, **changes}, second])


def test_serialization_identity_and_missing_targets():
    state = {}
    for ts in range(0, 901, 30):
        sample = frame(ts, room_c=22 + ts / 3000)
        sample["units"][1]["reported_ts"] = 0
        if ts == 600:
            sample["power_fresh"] = False
        model.observe(state, sample)
    assert state["target_samples"] == [1, 0, 0]
    assert any(state["weights"][0])
    assert not any(state["weights"][1]) and not any(state["weights"][2])
    restored = json.loads(json.dumps(state, allow_nan=False))
    assert model.valid_state(restored, ["climate.b", "climate.a"])
    assert not model.valid_state(restored, ["climate.c", "climate.a"])
    sample = frame(930)
    prediction = model.predict(restored, sample, sample["units"])
    assert restored == state
    sample["units"].reverse()
    reverse = model.predict(restored, sample, sample["units"])
    assert prediction["rooms_c"] == reverse["rooms_c"][::-1]
    assert prediction["power_w"] == reverse["power_w"]
    model.reset_pending(restored)
    assert "pending" not in restored
    restored["covariance"][0][0] = float("nan")
    assert not model.valid_state(restored, ["climate.b", "climate.a"])


@pytest.mark.parametrize(
    "change",
    (
        {"setpoint_c": 22.5},
        {"setpoint_c": 21.5},
        {"fan": 20},
        {"fan": 60},
        {"mode": "off"},
    ),
)
def test_learns_both_outputs_and_cross_room_effect_of_readback(change):
    state = {}
    original = frame(0)
    actions = frame(0, **change)["units"]
    baseline = model.predict(state, original, actions)
    for i in range(24):
        model.reset_pending(state)
        start = i * 1800
        model.observe(state, frame(start))
        for delta in range(0, 901, 300):
            sample = frame(start + 300 + delta, **change)
            sample["units"][0]["room_c"] += delta / 3000
            sample["units"][1]["room_c"] += delta / 6000
            if delta:
                sample["power_w"] = 1250
            result = model.observe(state, sample)
        assert result["power_w"] == 1250
    assert state["target_samples"] == [24, 24, 24]
    prediction = model.predict(state, original, actions)
    assert prediction["confidence"] > 0.5
    assert prediction["power_w"] > baseline["power_w"]
    assert prediction["rooms_c"][0] > baseline["rooms_c"][0]
    assert prediction["rooms_c"][1] > baseline["rooms_c"][1]
    other = {**original, "outdoor_c": -10}
    assert model.predict(state, other, actions)["confidence"] == 0
    for u in original["units"]:
        u["temperature"] = "sensor.shared"
    shared = model.predict(state, original, actions)
    assert shared["rooms_c"][0] == shared["rooms_c"][1]


def test_half_steps_conditioned_on_fan_and_weather():
    state = {}
    start = 0
    for _ in range(16):
        for fan, outdoor, delta in [(20, -10, 0.02), (80, -10, 0.3), (80, 10, 0.03)]:
            model.reset_pending(state)
            for step in range(5):
                sample = frame(
                    start,
                    fan=fan,
                    setpoint_c=22.5 if step else 22,
                    room_c=22 + (delta if step == 4 else 0),
                )
                sample["outdoor_c"] = outdoor
                model.observe(state, sample)
                start += 300

    def forecast(fan, outdoor):
        old = frame(0, fan=fan)
        old["outdoor_c"] = outdoor
        return model.predict(state, old, frame(0, fan=fan, setpoint_c=22.5)["units"])[
            "rooms_c"
        ][0]

    assert forecast(80, -10) > forecast(20, -10)
    assert forecast(80, -10) > forecast(80, 10)


def test_quarter_boundary_and_gap():
    state = {}
    model.observe(state, frame(0))
    for ts in (300, 600, 900):
        model.observe(state, frame(ts, setpoint_c=22.5))
    result = model.observe(state, frame(1200, room_c=22.1))
    assert result["origin"]["units"][0]["setpoint_c"] == 22
    assert result["actions"][0]["setpoint_c"] == 22.5
    assert result["power_w"] is None
    assert state["samples"] == 1
    # Duplicates, an intervening change and a gap cannot complete the window.
    for ts in (1200, 1500, 1800, 2750, 3050):
        model.observe(state, frame(ts, fan=20 if ts == 1500 else 40))
    assert state["samples"] == 1
    stale = frame(3350)
    stale["units"][1]["reported_ts"] -= 1801
    model.observe(state, stale)
    assert "pending" not in state
    assert state["samples"] == 1


def test_replay_actual_sources_no_commands_and_temporal_scoring(tmp_path):
    entry = {
        "data": {
            "power_sensor": "sensor.p",
            "outdoor_temperature": "sensor.out",
            "units": [{"climate": "climate.a", "temperature": "sensor.t"}],
        }
    }
    selection = {
        "history": {
            "power_entity": "sensor.p",
            "outdoor_entity": "sensor.out",
            "head_entities": {"one": "climate.a"},
            "room_sensors": {"room": "sensor.t"},
        },
        "rooms": {"room": {"heads": ["one"]}},
    }
    legacy = {"experiment": {"selection": selection}}
    path = tmp_path / "aligned.json.gz"
    rows = []
    for i in range(8):
        item = {
            "selection_mode_one": "heat",
            "selection_fan_one": "20%",
            "selection_setpoint_one": 22 + (i > 0) * 0.5,
            "selection_room_room": 21 + i / 10,
            "t_outdoor_c": 10,
        }
        item.update({k + "_age_min": 5 for k in item})
        item.update(
            interval_end_utc=datetime.fromtimestamp(300 * (i + 1), UTC).isoformat(),
            ac_power_w=550,
            ac_power_w_age_min=4.97,
        )
        rows.append(item)
    with gzip.open(path, "wt") as dest:
        json.dump(rows, dest)
    data = read_rows([path, path], 2400)
    seed, report = prepare(entry, legacy, data, validation_from=1500)
    assert report["samples"] == 2
    assert report["events"] == {"+0.5K": 1}
    assert report["validation"]["all"]["n"] == 1
    assert report["validation"]["all"]["persistence_k"] == pytest.approx(0.3)
    assert "pending" not in seed["model"]
    assert "sample" not in seed["forecast"]
    assert seed["forecast"]["quarters"]["0"] == [550 * 900, 900]
    stale = deepcopy(data)
    stale[1800]["ac_power_w_age_min"] = 5.03
    _, masked = prepare(entry, legacy, stale, 0)
    assert masked["target_samples"] == [2, 1]
    for flag in ("possible", "active"):
        interrupted = deepcopy(data)
        interrupted[1800]["defrost_state"] = flag
        _, filtered = prepare(entry, legacy, interrupted, 0)
        assert filtered["samples"] == 1
    invalid = deepcopy(entry)
    invalid["data"]["units"][0]["temperature"] = "sensor.changed"
    with pytest.raises(ValueError):
        prepare(invalid, legacy, data, 0)
    with pytest.raises(ValueError):
        read_rows([path], 2399)


def test_masked_room_retains_gain():
    state = {}
    for ts in (0, 299, 603, 904):
        sample = frame(ts)
        sample["units"][0]["reported_ts"] = 0
        model.observe(state, sample)
        if not ts:
            before = deepcopy(state["covariance"])
    assert state["target_samples"] == [0, 1, 1]
    assert state["covariance"] == before
    assert state["other_covariances"][0] != before


def test_stationary_gain_stays_adaptive():
    state = model._new(["climate.a"])
    x = [1.0] + [0.0] * (len(state["covariance"]) - 1)
    for _ in range(2200):
        model._update(state, x, [0, 0], [], [0.01, 0.5])
    assert model.valid_state(state, ["climate.a"])
    assert state["covariance"][0][0] > 0.001


def test_year_of_mixed_excitation_preserves_symmetry(monkeypatch):
    from random import Random

    # Exercise the real update and validation on a small design matrix.
    monkeypatch.setattr(model, "_dimension", lambda n: 7)
    entities = ["climate.a"]
    state = model._new(entities)
    rng = Random(2)
    for k in range(50000):
        x = [1.0, *(rng.uniform(-1, 1) for _ in range(4)), float(k % 997 == 0), 0.0]
        model._update(state, x, [0, 0], [], [0.01, 0.5])
        if (k + 1) % 5000 == 0:
            assert model.valid_state(state, entities)
            for cov in (state["covariance"], *state["other_covariances"]):
                assert (
                    max(
                        abs(v - cov[j][i])
                        for i, row in enumerate(cov)
                        for j, v in enumerate(row)
                    )
                    < 1e-9
                )


def test_device_quiet_upgrade_and_missing():
    entities = ["climate.a", "climate.b"]
    state = model._new(entities)
    state["schema"] = 1
    state["weights"] = [[0.2] * 37 for _ in range(3)]
    state["covariance"] = [row[:37] for row in state["covariance"][:37]]
    model.migrate(state, entities)
    assert model.valid_state(state, entities)
    assert state["weights"][0] == [0.2] * 37 + [0, 0]
    for ts in range(0, 901, 300):
        model.observe(state, frame(ts, quiet=None))
    assert state["samples"] == 0
    for ts in range(1200, 2101, 300):
        model.observe(state, frame(ts, quiet=True))
    assert state["samples"] == 1
    assert all(row[-2] and not row[-1] for row in state["weights"])
