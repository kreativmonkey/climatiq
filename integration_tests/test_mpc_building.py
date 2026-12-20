"""Load the portable core directly without running HA package initialization."""

from copy import deepcopy
from importlib import import_module
import json
from pathlib import Path
import sys
from types import ModuleType

import pytest

package = ModuleType("_building_tests")
package.__path__ = [str(Path(__file__).parents[1] / "custom_components/climatiq/core")]
sys.modules[package.__name__] = package
building = import_module("_building_tests.building")


def frame(ts, room=20, **options):
    unit = dict(
        temperature="sensor.room",
        entity="climate.a",
        room_c=room,
        reported_ts=ts,
        mode="off",
        setpoint_c=23,
        fan=100,
        kind="air_to_air",
    )
    return dict(ts=ts, outdoor_c=5, power_w=None, units=[unit | options])


def profile(state, f):
    return building.profiles(state, f)["sensor.room"]


def test_simulation_inertia_and_energy_balance():
    zones = {
        "hot": dict(room_c=24, mass_c=25, loss_per_h=0, coupling={"cold": 0.1}),
        "cold": dict(room_c=18, loss_per_h=0, coupling={"hot": 0.1}),
    }
    result = building.simulate(zones, 5, 120)
    assert zones["hot"]["room_c"] == 24
    assert 18 < result["cold"]["room_c"] < result["hot"]["room_c"] < 24
    assert sum(z["room_c"] + 5 * z["mass_c"] for z in result.values()) == pytest.approx(
        42 + 5 * 43
    )
    assert result["hot"]["mass_c"] > result["hot"]["room_c"]


def test_shared_meter_probe_and_idle():
    f = frame(0, mode="heat")
    f["power_w"] = 1010
    f["units"].append(dict(f["units"][0], entity="climate.b"))
    state = {}
    building.observe(state, f)
    assert len(building.profiles(state, f)) == 1
    assert profile(state, f)["delivered_k_h"] == pytest.approx(2)
    assert profile(state, f)["heat_k_h"] == 4
    f["units"][1]["temperature"] = "sensor.b"
    assert profile(state, f)["delivered_k_h"] == 1
    f["power_w"] = 0
    assert profile(state, f)["delivered_k_h"] == 0


def test_radiator_valve_lag_and_heat_after_shutoff():
    state = {}
    for t, valve in [(0, 0), (600, 100), (1200, 0), (1800, 0)]:
        f = frame(t, kind="radiator", mode="heat" if valve else "off", valve_pct=valve)
        building.observe(state, f)
        if t == 1200:
            coast = profile(state, f)["delivered_k_h"]
    assert 0 < profile(state, f)["delivered_k_h"] < coast < 1
    assert profile(state, f)["heat_samples"] == 2


def test_prequential_and_previous_command():
    state = {}
    first = frame(0, mode="heat")
    building.observe(state, first)
    predicted = profile(state, first)["forecast_c"]["15"]
    second = frame(900, 20.5)
    building.observe(state, second)
    p = profile(state, second)
    assert p["heat_k_h"] > 2
    assert p["quality"]["15"] == dict(
        p90_abs_error_c=pytest.approx(abs(20.5 - predicted)),
        samples=1,
        mae_c=pytest.approx(abs(20.5 - predicted)),
        persistence_mae_c=0.5,
    )
    assert p["quality"]["30"]["samples"] == 0


def test_online_learning_transfer_validation_and_bounded_history():
    state = {}
    zones = {"a": dict(room_c=20, loss_per_h=0.055)}
    for i in range(360):
        heat = i % 24 < 12
        f = frame(
            i * 600, zones["a"]["room_c"], mode="heat" if heat else "off", setpoint_c=35
        )
        building.observe(state, f)
        zones["a"]["delivered_k_h"] = 1.5 if heat else 0
        zones = building.simulate(zones, 5, 10)
    saved = json.loads(json.dumps(state, allow_nan=False))
    p = profile(state, f)
    assert saved == state
    assert p["loss_per_h"] == pytest.approx(0.055, abs=0.006)
    assert p["heat_k_h"] == pytest.approx(1.5, abs=0.15)
    assert 0.4 < p["confidence"] <= 1
    assert p["quality"]["60"]["samples"] == 96
    assert p["quality"]["60"]["mae_c"] < p["quality"]["60"]["persistence_mae_c"]
    assert p["quality"]["1440"]["samples"] > 0
    assert all(len(q) <= 12 for q in state["homes"]["sensor.room"]["pending"].values())
    changed = frame(360 * 600, zones["a"]["room_c"], kind="radiator")
    building.observe(state, changed)
    new = profile(state, changed)
    assert new["loss_per_h"] == p["loss_per_h"]
    assert new["heat_k_h"] == 1
    assert new["confidence"] == new["heat_samples"] == 0
    back = frame(361 * 600)
    building.observe(state, back)
    assert profile(state, back)["heat_k_h"] == p["heat_k_h"]


def test_missing_stale_out_of_order_and_discontinuity():
    state = {}
    building.observe(state, {})
    assert state == {}
    for t in (0, 600, 1200, 1800):
        building.observe(state, frame(t, reported_ts=0))
    assert profile(state, frame(1800))["samples"] == 0
    saved = deepcopy(state)
    building.observe(state, frame(0))
    assert state == saved
    assert building.profiles(state, frame(3600, reported_ts=0)) == {}
    f = frame(86400, 10, fan=None, mode="unknown", setpoint_c=None)
    f.update(power_w=float("nan"), outdoor_c=None)
    building.observe(state, f)
    p = profile(state, f)
    assert p["samples"] == p["confidence"] == 0
    assert p["mass_c"] == 10
    json.dumps([state, p], allow_nan=False)


def test_coupling_requires_reversal():
    state = {}
    # Generate passive intervals with a controlled warm then cold neighbour.
    room = mass = 20
    for i in range(36):
        peer = room + (4 if i < 18 else -4)
        f = frame(600 * i, room)
        f["units"].append(
            dict(f["units"][0], entity="climate.b", temperature="sensor.b", room_c=peer)
        )
        building.observe(state, f)
        if i == 17:
            assert profile(state, f)["coupling"] == {}
        room, mass = (
            room
            + (0.035 * (5 - room) + 0.5 * (mass - room) + 0.12 * (peer - room)) / 6,
            mass + (room - mass) / 60,
        )
    assert profile(state, f)["coupling"]["sensor.b"] > 0.03


def test_metered_capacity_survives_meter_dropout():
    state = {}
    for i in range(60):
        f = frame(i * 600, mode="heat")
        f["power_w"] = 510
        building.observe(state, f)
    p = profile(state, f)
    assert p["heat_k_h"] == pytest.approx(p["delivered_k_h"], rel=0.02)
    f["power_w"] = None
    assert profile(state, f)["delivered_k_h"] == p["heat_k_h"]


def test_reversing_peer_without_predictive_value():
    state = {}
    for i in range(100):
        f = frame(i * 600, 20 + 0.05 * (i % 2))
        f["units"].append(
            dict(
                f["units"][0],
                entity="climate.b",
                temperature="sensor.b",
                room_c=16 if i % 4 < 2 else 24,
            )
        )
        building.observe(state, f)
    assert profile(state, f)["coupling"] == {}
