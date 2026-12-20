"""Portable ventilation observations, learning, and room forecasts."""

from copy import deepcopy
import json

import pytest

from integration_tests.test_mpc_building import building, frame

ROOM = "sensor.room"
PEER = "sensor.peer"


def _frame(ts, room=20, peer=20):
    report = frame(ts, room=room)
    report["units"].append(
        dict(report["units"][0], temperature=PEER, entity="climate.peer", room_c=peer)
    )
    return report


def _sensors(report, mode, flow, supply, extract):
    air = dict(flow_m3_h=flow, supply_c=supply, extract_c=extract)
    if mode == "local":
        report["local_ventilation"] = {ROOM: dict(air, flow_m3_h=flow / 2)}
    else:
        report["ventilation"] = air
    return report


def _train(mode, *, varied=True, effect=True):
    state = {}
    room = mass = 22
    for step in range(90):
        report = _frame(step * 600, room, room)
        outdoor = room - (13 + step % 5)
        report["outdoor_c"] = outdoor
        supply = outdoor + 0.75 * (room - outdoor)
        flow = 180 if not varied else [320, 40, 260, 100][step % 4]
        _sensors(report, mode, flow, supply, room)
        building.observe(state, report)
        # Passive envelope plus the sensible load of the supplied air.
        loss = 0.035 * (outdoor - room)
        air = 0.0025 * 0.335 * flow / 2 * (supply - room) if effect else 0
        room += (loss + air + 0.5 * (mass - room)) / 6
        mass += (room - mass) / 60
    return state, report


def test_power_and_recovery_with_shared_probe_and_partial_air_data():
    report = _frame(0, room=24, peer=18)
    report = _sensors(report, "central", 200, 17, 21)
    report["units"].append(dict(report["units"][0], entity="climate.second"))
    profiles = building.profiles({}, report)
    warm = profiles[ROOM]["ventilation"]
    cool = profiles[PEER]["ventilation"]
    assert warm["mode"] == "central" and warm["status"] == "learning"
    assert warm["system_sensible_w"] == pytest.approx(0.335 * 200 * -4)
    assert warm["central"]["recovery_fraction"] == 0.75
    assert warm["sensible_w"] == pytest.approx(0.335 * 100 * -7)
    assert cool["sensible_w"] == pytest.approx(0.335 * 100 * -1)
    assert warm["adjustment_k_h"] == cool["adjustment_k_h"] == 0

    report["ventilation"].update(flow_m3_h=float("nan"), extract_c=None)
    partial = building.profiles({}, report)[ROOM]["ventilation"]
    assert partial["status"] == "partial"
    assert partial["adjustment_k_h"] == 0
    assert partial["system_sensible_w"] is None
    assert partial["central"]["supply_c"] == 17
    json.dumps(partial, allow_nan=False)


def test_decentralized_can_use_room_extract_and_stays_local():
    report = _sensors(_frame(0, room=20, peer=17), "local", 120, 15, None)
    sample = report["local_ventilation"][ROOM]
    del sample["extract_c"]
    profiles = building.profiles({}, report)
    local = profiles[ROOM]["ventilation"]
    assert local["mode"] == "local" and local["status"] == "learning"
    assert local["local"]["extract_basis"] == "room"
    assert local["local"]["extract_c"] == 20
    assert local["sensible_w"] == pytest.approx(-100.5)
    assert "ventilation" not in profiles[PEER]
    sample["extract_c"] = None
    stale = building.profiles({}, report)[ROOM]["ventilation"]
    assert (
        stale["status"] == "partial"
        and stale["local"]["extract_basis"] == "unavailable"
    )
    sample.pop("supply_c")
    partial = building.profiles({}, report)[ROOM]["ventilation"]
    assert partial["status"] == "partial" and partial["sensible_w"] is None


@pytest.mark.parametrize("mode", ["central", "local"])
def test_learning_preserves_effective_loss_and_uses_signed_variation(mode):
    state, report = _train(mode)
    model = building.profiles(state, report)[ROOM]
    assert model["ventilation"]["status"] == "validated"
    assert model["ventilation"]["validation_samples"] >= 12
    assert model["loss_per_h"] > 0.035
    field = (
        report["ventilation"]
        if mode == "central"
        else report["local_ventilation"][ROOM]
    )
    original_flow = field["flow_m3_h"]
    field["flow_m3_h"] = 180 if mode == "central" else 90
    typical = building.profiles(state, report)[ROOM]["ventilation"]
    assert typical["adjustment_k_h"] == pytest.approx(0, abs=0.05)
    field["flow_m3_h"] = 0
    lower_air = building.profiles(state, report)[ROOM]
    field["flow_m3_h"] = original_flow * 6
    higher_air = building.profiles(state, report)[ROOM]
    assert 0 < lower_air["ventilation"]["adjustment_k_h"] <= 0.75
    assert -0.75 <= higher_air["ventilation"]["adjustment_k_h"] < 0
    assert (
        lower_air["physical_forecast_c"]["60"] > higher_air["physical_forecast_c"]["60"]
    )
    assert lower_air["loss_per_h"] == higher_air["loss_per_h"] == model["loss_per_h"]
    saved = json.loads(json.dumps(state, allow_nan=False))
    assert building.profiles(saved, report)[ROOM] == higher_air

    field["source_id"] = "replacement-sensors"
    changed = building.profiles(state, report)[ROOM]["ventilation"]
    assert changed["source_id"] != higher_air["ventilation"]["source_id"]
    assert changed["status"] == "learning" and changed["adjustment_k_h"] == 0

    partial = deepcopy(report)
    (
        partial["ventilation"]
        if mode == "central"
        else partial["local_ventilation"][ROOM]
    ).pop("supply_c")
    missing = deepcopy(partial)
    missing.pop("ventilation" if mode == "central" else "local_ventilation")
    result = building.profiles(state, partial)[ROOM]
    assert (
        result["physical_forecast_c"]
        == building.profiles(state, missing)[ROOM]["physical_forecast_c"]
    )
    assert result["ventilation"]["status"] == "partial"
    assert result["ventilation"]["adjustment_k_h"] == 0


@pytest.mark.parametrize("varied,effect", [(False, True), (True, False)])
def test_unidentifiable_or_unhelpful_ventilation_never_changes_forecast(varied, effect):
    state, report = _train("central", varied=varied, effect=effect)
    model = building.profiles(state, report)[ROOM]
    assert model["ventilation"]["status"] == "learning"
    assert model["ventilation"]["adjustment_k_h"] == 0
    report.pop("ventilation")
    assert (
        model["physical_forecast_c"]
        == building.profiles(state, report)[ROOM]["physical_forecast_c"]
    )


@pytest.mark.parametrize("mode", ["central", "local"])
def test_only_central_recovery_connects_peer_heating_to_room_forecast(mode):
    state, report = _train(mode)
    mild = building.profiles(state, report)[ROOM]
    report["units"][1].update(mode="heat", setpoint_c=40)
    warm_peer = building.profiles(state, report)[ROOM]
    assert mild["ventilation"]["status"] == "validated"
    assert mild["coupling"] == warm_peer["coupling"] == {}
    assert (
        mild["ventilation"]["adjustment_k_h"]
        == warm_peer["ventilation"]["adjustment_k_h"]
    )
    if mode == "central":
        assert (
            warm_peer["physical_forecast_c"]["120"] > mild["physical_forecast_c"]["120"]
        )
    else:
        assert warm_peer["physical_forecast_c"] == mild["physical_forecast_c"]
