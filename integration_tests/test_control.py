"""Pure and loopback HTTP checks; no Home Assistant or external connections."""

import copy
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from http.client import HTTPConnection, HTTPResponse
from unittest.mock import patch

import pytest

from app import control as planner
from app import preview, server

REQUEST_ID = "0123456789abcdef0123456789abcdef"


def carried_unit(**changes):
    return unit(last_known=True, **{"samples": [[900, 19]], **changes})


@pytest.mark.parametrize("age", [300.001, 301, 900, 1800])
@pytest.mark.parametrize("room,target", [(19, 22.5), (25, 21.5)])
def test_last_known_single_real_report(call, age, room, target):
    item = carried_unit(samples=[[age, room]])
    original = copy.deepcopy(item)
    assert call(payload([item]))["command"] == {
        "index": 0,
        "from_c": 22,
        "to_c": target,
    }
    assert item == original


@pytest.mark.parametrize("room", [20, 22, 24])
def test_last_known_within_band_holds(call, room):
    assert call(payload([carried_unit(samples=[[900, room]])]))["command"] is None


def test_last_known_does_not_infer_trend_or_require_synthetic_samples(call):
    assert (
        call(payload([carried_unit(samples=[[1500, 18], [1200, 19]])]))["command"][
            "to_c"
        ]
        == 22.5
    )


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("step", [0.5, 1])
def test_last_known_attested_margin(call, direction, step):
    current = 24 if direction > 0 else 20
    item = carried_unit(
        samples=[[1800, 19 if direction > 0 else 25]],
        setpoint_c=current,
        step_c=step,
        setpoint_margin_c=step,
    )
    assert call(payload([item]))["command"]["to_c"] == current + direction * step
    item["setpoint_margin_c"] = 0
    assert call(payload([item]))["command"]["to_c"] == current + direction * step


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked": True},
        {"setpoint_c": 22.25},
        {"step_c": 0.25},
        {"device_max_c": 22},
        {"setpoint_c": 30, "max_c": 28, "setpoint_margin_c": 3},
        {"setpoint_c": None},
        {"device_min_c": None},
        {"min_c": 15},
        {"samples": [[900, 25]], "setpoint_c": 16, "setpoint_margin_c": 3},
    ],
)
def test_last_known_keeps_safety_checks(call, changes):
    assert call(payload([carried_unit(**changes)]))["command"] is None


def test_last_known_priority_and_no_flag_legacy(call):
    old = carried_unit(samples=[[900, 10]])
    fresh = unit()
    assert call(payload([old, fresh]))["command"]["index"] == 1
    assert call(payload([old, unit(blocked=True)]))["command"]["index"] == 0
    del old["last_known"]
    assert call(payload([old]))["command"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"last_known": False},
        {"last_known": None},
        {"last_known": 1},
        {"last_known": "true"},
        {"mode": "off"},
        {"mode": "other"},
        {"samples": []},
        {"samples": [[300, 19]]},
        {"samples": [[0, 19]]},
        {"samples": [[1800.001, 19]]},
        {"samples": [[900, 4.99]]},
        {"samples": [[900, 35.01]]},
        {"samples": [[900, 19], [900, 18]]},
        {"samples": [[900, None]]},
        {"samples": [[900, True]]},
        {"samples": [[900, float("inf")]]},
        {"economic_step": "advance"},
        {"economic_step": "return"},
        {"economic_step": None},
        {"allow_heat_start": False},
        {"allow_heat_start": True},
        {"rollback_c": 0},
        {"rollback_c": None},
    ],
)
def test_invalid_last_known_rejects_entire_request(endpoint, changes):
    item = carried_unit()
    item.update(changes)
    # Even an otherwise actionable fresh peer must not bypass validation.
    data = payload([unit(), item])
    with pytest.raises(ValueError):
        planner.control(data)
    assert http(endpoint, json.dumps(data))[0] == 400


def test_last_known_unsorted_real_history_uses_youngest(call):
    item = carried_unit(samples=[[901, 25], [1800, 22], [900, 19]])
    assert call(payload([item]))["command"]["to_c"] == 22.5


def unit(**changes):
    return {
        "min_c": 20,
        "max_c": 24,
        "mode": "heat",
        "samples": [[180, 19.5], [60, 19.4]],
        "setpoint_c": 22,
        "device_min_c": 16,
        "device_max_c": 30,
        "step_c": 0.5,
        "blocked": False,
        **changes,
    }


def payload(units=None, **changes):
    return {
        "full_range": True,
        "request_id": REQUEST_ID,
        "outdoor_c": None,
        "units": [unit()] if units is None else units,
        **changes,
    }


def rollback_unit(**changes):
    values = {
        "mode": "heat",
        "samples": [],
        "setpoint_c": 25,
        "max_c": 23,
        "rollback_c": 24.5,
    }
    values.update(changes)
    return unit(**values)


@pytest.fixture(scope="module")
def endpoint():
    with server.Server(("127.0.0.1", 0), server.Handler) as httpd:
        worker = threading.Thread(
            target=lambda: httpd.serve_forever(poll_interval=0.01)
        )
        worker.start()
        yield httpd.server_address
        httpd.shutdown()
        worker.join(timeout=3)
        assert not worker.is_alive()


def http(endpoint, body, headers=None, path="/v1/control", method="POST"):
    connection = HTTPConnection(*endpoint, timeout=3)
    try:
        connection.request(
            method,
            path,
            body=body,
            headers=headers or {"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


@pytest.fixture(params=["direct", "http"])
def call(request, endpoint):
    def invoke(data):
        if request.param == "direct":
            return planner.control(data)
        status, result = http(endpoint, json.dumps(data))
        assert status == 200
        return result

    return invoke


@pytest.mark.parametrize(
    ("changes", "to_c"),
    [
        ({}, 22.5),
        ({"samples": [[62, 19.5], [32, 19.4], [2, 19.3]]}, 22.5),
        ({"step_c": 1}, 23),
        ({"samples": [[180, 24.5], [60, 24.6]]}, 21.5),
        ({"samples": [[180, 19.4], [60, 19.4]]}, 22.5),
        ({"samples": [[600, 19.5], [300, 19.4]]}, 22.5),
        ({"samples": [[60, 19.5], [0, 19.4]]}, 22.5),
        ({"samples": [[60, 19.4], [180, 19.5]]}, 22.5),
        ({"setpoint_c": 22.5, "device_min_c": 16.5, "step_c": 1}, 23.5),
        ({"device_min_c": 10, "device_max_c": 35}, 22.5),
    ],
)
def test_one_checked_step(call, changes, to_c):
    data = payload([unit(**changes)])
    snapshot = copy.deepcopy(data)
    expected = {
        "request_id": REQUEST_ID,
        "command": {"index": 0, "from_c": data["units"][0]["setpoint_c"], "to_c": to_c},
    }
    assert call(data) == expected
    assert call(data) == expected
    assert data == snapshot


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked": True},
        {"samples": [[62, 19.5], [32, 20.0], [2, 19.3]]},
        {"mode": "off"},
        {"mode": "other"},
        {"step_c": None},
        {"step_c": 0.3},
        {"step_c": 2},
        {"device_min_c": None},
        {"device_max_c": None},
        {"setpoint_c": None},
        {"setpoint_c": 22.25},
        {"setpoint_c": 15.5},
        {"setpoint_c": 30.5},
        {"setpoint_c": 30},
        {"setpoint_c": 20, "device_min_c": 21},
        {"setpoint_c": 22, "device_max_c": 22.4},
        {"setpoint_c": 16, "samples": [[180, 25], [0, 25]]},
        {"min_c": 15.9},
        {"max_c": 28.1},
        {"samples": []},
        {"samples": [[0, 19]]},
        # Outside the trend window of a sensor reporting every minute.
        {"samples": [[600.001, 19.5], [0, 19.4]], "report_interval_s": 60},
        {"samples": [[600.0000001, 19.5], [0, 19.4]], "report_interval_s": 60},
        {"samples": [[500, 19.5], [300.001, 19.4]]},
        {"samples": [[500, 19.5], [300.0000001, 19.4]]},
        {"samples": [[59.999, 19.5], [0, 19.4]]},
        {"samples": [[59.9999999, 19.5], [0, 19.4]]},
        {"samples": [[120, 19.5], [60, 20], [0, 19.4]]},
        {"samples": [[180, 19.4], [0, 19.5]]},
        {"samples": [[180, 25], [0, 24.5]]},
        {"samples": [[600, 18], [120, 19.5], [0, 19.4]]},
        {"samples": [[600, 26], [120, 24.5], [0, 24.6]]},
        {"samples": [[180, 20], [0, 20]]},
        {"samples": [[180, 24], [0, 24]]},
        {"samples": [[180, 19], [0, 25]]},
    ],
)
def test_no_unsafe_or_unneeded_command(call, changes):
    assert call(payload([unit(**changes)])) == {
        "request_id": REQUEST_ID,
        "command": None,
    }


def margin_unit(direction=1, **changes):
    return unit(
        **{
            "min_c": 21.5,
            "max_c": 23,
            "setpoint_c": 23 if direction > 0 else 21.5,
            "setpoint_margin_c": 0.5,
            "samples": [[300, 21.0], [150, 21.0], [0, 21.0]]
            if direction > 0
            else [[300, 24.0], [150, 24.0], [0, 24.0]],
            **changes,
        }
    )


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("step", [0.5, 1])
def test_margin_separates_room_comfort_from_device_setpoint(call, direction, step):
    changes = {"step_c": step, "setpoint_margin_c": step}
    if direction < 0 and step == 1:
        changes.update(min_c=22, setpoint_c=22)
    item = margin_unit(direction, **changes)
    data = payload([item])
    before = copy.deepcopy(data)
    assert call(data) == {
        "request_id": REQUEST_ID,
        "command": {
            "index": 0,
            "from_c": item["setpoint_c"],
            "to_c": item["setpoint_c"] + direction * step,
        },
    }
    assert data == before


@pytest.mark.parametrize("direction", [1, -1])
def test_missing_or_zero_margin_allows_full_range(call, direction):
    item = margin_unit(direction)
    del item["setpoint_margin_c"]
    expected = call(payload([item]))
    assert expected["command"]["to_c"] == item["setpoint_c"] + direction * 0.5
    assert call(payload([item])) == expected
    item["setpoint_margin_c"] = 0
    assert call(payload([item])) == expected
    # Inside the original directional cap, short evidence remains sufficient.
    for margin in (None, 0, 0.5, 3):
        ordinary = unit(setpoint_c=22, samples=[[60, 19.5], [0, 19.4]])
        if margin is not None:
            ordinary["setpoint_margin_c"] = margin
        assert call(payload([ordinary])) == {
            "request_id": REQUEST_ID,
            "command": {"index": 0, "from_c": 22.0, "to_c": 22.5},
        }


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("margin", [0.5, 1, 1.5, 2, 2.5, 3])
def test_all_supported_positive_margins(call, direction, margin):
    assert (
        call(payload([margin_unit(direction, setpoint_margin_c=margin)]))["command"]
        is not None
    )


@pytest.mark.parametrize("direction", [1, -1])
def test_margin_at_original_cap_does_not_require_long_evidence(call, direction):
    item = margin_unit(
        direction,
        setpoint_c=22.5 if direction > 0 else 22,
        samples=[[60, 21 if direction > 0 else 24], [0, 21 if direction > 0 else 24]],
    )
    command = call(payload([item]))["command"]
    assert command["to_c"] == (23 if direction > 0 else 21.5)


@pytest.mark.parametrize(
    ("changes", "direction", "expected"),
    [
        ({"max_c": 23.2}, 1, 23.5),
        ({"min_c": 21.3}, -1, 21),
        ({"device_min_c": 16.5, "step_c": 1, "setpoint_margin_c": 1}, -1, 20.5),
    ],
)
def test_margin_respects_grid_origin_and_non_grid_comfort_bounds(
    call, changes, direction, expected
):
    assert (
        call(payload([margin_unit(direction, **changes)]))["command"]["to_c"]
        == expected
    )


@pytest.mark.parametrize("direction", [1, -1])
def test_margin_does_not_override_recovering_trends(call, direction):
    item = margin_unit(
        direction,
        samples=(
            [[300, 20.5], [150, 20.8], [0, 21.0]]
            if direction > 0
            else [[300, 25], [150, 24.5], [0, 24]]
        ),
    )
    assert call(payload([item]))["command"] is None
    # The five-minute window cannot bypass the longer existing trend either.
    item = margin_unit(direction)
    item["samples"].insert(0, [600, 20 if direction > 0 else 25])
    assert call(payload([item]))["command"] is None
    # Nor may a non-recovering long slope hide recovery in the newest pair.
    item = margin_unit(
        direction,
        samples=(
            [[300, 21], [150, 20], [60, 20], [0, 20.1]]
            if direction > 0
            else [[300, 24], [150, 25], [60, 25], [0, 24.9]]
        ),
    )
    assert call(payload([item]))["command"] is None
    # An excursion at 90 s must not be hidden by a valid final 60 s pair.
    item = margin_unit(direction)
    item["samples"] = [
        [300, 21 if direction > 0 else 24],
        [90, 22],
        [60, 21 if direction > 0 else 24],
        [0, 21 if direction > 0 else 24],
    ]
    assert call(payload([item]))["command"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked": True},
        {"mode": "off"},
        {"mode": "other"},
        {"setpoint_c": 23.25},
        {"step_c": None},
        {"step_c": 0.3},
        {"device_min_c": None},
        {"device_max_c": None},
        {"device_max_c": 23.4},
        {"setpoint_c": 30, "setpoint_margin_c": 3, "max_c": 28},
    ],
)
def test_margin_keeps_all_existing_safety_limits(call, changes):
    assert call(payload([margin_unit(**changes)]))["command"] is None


@pytest.mark.parametrize(
    "margin",
    [
        True,
        False,
        None,
        -0.5,
        3.5,
        0.1,
        "0.5",
        float("nan"),
        float("inf"),
        -float("inf"),
        [],
        {},
        10**400,
    ],
)
def test_bad_margin_rejects_entire_control_request(endpoint, margin):
    data = payload([margin_unit(), margin_unit(blocked=True, setpoint_margin_c=margin)])
    with pytest.raises(ValueError):
        planner.control(data)
    assert http(endpoint, json.dumps(data)) == (400, {"error": "request_rejected"})


@pytest.mark.parametrize("margin", [0, 0.5])
def test_margin_is_control_only(endpoint, margin):
    preview_unit = {
        k: v for k, v in margin_unit(setpoint_margin_c=margin).items() if k != "blocked"
    }
    with pytest.raises(ValueError):
        preview.preview({"outdoor_c": None, "units": [preview_unit]})
    assert (
        http(
            endpoint,
            json.dumps({"outdoor_c": None, "units": [preview_unit]}),
            path="/v1/preview",
        )[0]
        == 400
    )
    assessment = {
        "outdoor_c": None,
        "humidity_pct": None,
        "units": [
            {"room_c": 21, "min_c": 20, "max_c": 24, "setpoint_margin_c": margin}
        ],
    }
    assert http(endpoint, json.dumps(assessment), path="/v1/assess")[0] == 400


def test_plant_selection_and_mode_conflict(call):
    assert call(payload([unit(blocked=True), unit(), unit()]))["command"]["index"] == 1
    assert call(payload([unit(), unit(mode="other", blocked=True)]))["command"] is None
    assert call(payload([unit(mode="off"), unit()]))["command"]["index"] == 1
    assert (
        call(payload([unit(), unit(samples=[[180, 25], [0, 25]])]))["command"]["index"]
        == 1
    )
    assert call(payload([unit(), unit()]))["command"]["index"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked": True},
        {"mode": "off"},
        {"samples": [[0, 22]]},
        {"setpoint_margin_c": 0},
        {"allow_heat_start": True},
        {"step_c": 0.3},
        {"device_min_c": 24.75},
        {"device_max_c": 21},
        {"max_c": 28.1},
        {"setpoint_c": 23},
        {"rollback_c": 24.5},
        {"rollback_c": 24},
        {"rollback_c": 25},
        {"rollback_c": 24.25},
    ],
)
def test_legacy_rollback_is_ignored(call, changes):
    assert call(payload([rollback_unit(**changes)]))["command"] is None


@pytest.mark.parametrize("changes", [{"mode": "cool"}, {"min_c": 24}])
def test_rollback_uses_normal_unit_validation(endpoint, changes):
    data = payload([rollback_unit(**changes)])
    with pytest.raises(ValueError):
        planner.control(data)
    assert http(endpoint, json.dumps(data)) == (400, {"error": "request_rejected"})


def test_explicit_heat_start_uses_first_comfort_midpoint_raster(call):
    item = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=16,
        samples=[[300, 18], [150, 18], [0, 18]],
    )
    assert call(payload([item]))["command"] == {
        "index": 0,
        "from_c": 16.0,
        "to_c": 22.0,
        "hvac_mode": "heat",
    }


@pytest.mark.parametrize("period", [300.1, 360, 600])
@pytest.mark.parametrize("learned", [True, False])
def test_heat_start_follows_report_cadence(call, period, learned):
    """Two contiguous intervals at the sensor's own cadence, never a fixed 310 s."""
    extra = {"report_interval_s": period} if learned else {}
    cold = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=16,
        samples=[[2 * period, 18], [period, 18], [0, 18]],
        **extra,
    )
    assert call(payload([cold]))["command"]["hvac_mode"] == "heat"
    # With a learned cadence one report missing in between (2 T) is forgiven;
    # without one it looks like a slower sensor ...
    gapped = {**cold, "samples": [[3 * period, 18], [2 * period, 18], [0, 18]]}
    command = call(payload([gapped]))["command"]
    assert (command or {}).get("hvac_mode") == ("heat" if learned else None)
    # ... two in a row (3 T) break the evidence.
    broken = {**cold, "samples": [[4 * period, 18], [3 * period, 18], [0, 18]]}
    assert call(payload([broken]))["command"] is None
    edge = {**cold, "samples": [[3.6 * period, 18], [2.6 * period, 18], [0, 18]]}
    assert call(payload([edge]))["command"] is None
    # One interval is not yet a persistent deviation.
    short = {**cold, "samples": [[period, 18], [0, 18]]}
    assert call(payload([short]))["command"] is None


@pytest.mark.parametrize("period", [360, 600])
def test_learned_cadence_keeps_slow_reports_fresh(call, period):
    item = unit(samples=[[period + 200, 19.5], [200, 19.4]], report_interval_s=period)
    assert call(payload([item]))["command"] == {"index": 0, "from_c": 22, "to_c": 22.5}
    item["report_interval_s"] = 60
    assert call(payload([item]))["command"] is None


def test_app_interval_ignores_resends_and_unrelated_gaps():
    from app import cadence

    assert cadence.interval(None, [600, 300, 299, 0]) == 299.5
    assert cadence.interval(None, [600, 0]) is None


def test_economic_window_is_relative_to_the_newest_report(call):
    """Same window rule as _direction: ages relative to the newest sample."""
    item = economic_unit(
        "advance",
        samples=[[2100, 25], [1500, 21.45], [900, 21.4]],
        report_interval_s=600,
    )
    # The 25 C report lies within two intervals of the newest one.
    assert call(payload([item]))["command"] is None


def test_plausible_silence_bridges_the_newest_gap(call):
    """HA attests a quiet on_change sensor; zero change across the gap."""
    history = [[3800, 18], [3700, 18], [3600, 18]]
    cold = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=16,
        samples=[*history, [0, 18]],
        report_interval_s=100,
        silence="plausible",
    )
    assert call(payload([cold]))["command"]["hvac_mode"] == "heat"
    unattested = {k: v for k, v in cold.items() if k != "silence"}
    assert call(payload([unattested]))["command"] is None


@pytest.mark.parametrize("bad", ["suspicious", "none", None, True])
def test_only_plausible_silence_is_accepted(endpoint, bad):
    data = payload([unit(silence=bad)])
    with pytest.raises(ValueError):
        planner.control(data)


@pytest.mark.parametrize("bad", [0, -1, 1801, True, "300", float("inf")])
def test_invalid_report_interval_rejects_request(endpoint, bad):
    item = unit(report_interval_s=bad)
    data = payload([item])
    with pytest.raises(ValueError):
        planner.control(data)
    if bad != float("inf"):
        assert http(endpoint, json.dumps(data)) == (
            400,
            {"error": "request_rejected"},
        )


@pytest.mark.parametrize("current", [22, 23])
def test_heat_start_always_targets_midpoint_raster(call, current):
    item = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=current,
        samples=[[300, 18], [150, 18], [0, 18]],
    )
    assert call(payload([item]))["command"] == {
        "index": 0,
        "from_c": float(current),
        "to_c": 22.0,
        "hvac_mode": "heat",
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "off", "allow_heat_start": False},
        {"mode": "off", "allow_heat_start": True, "blocked": True},
        {"mode": "off", "allow_heat_start": True, "samples": [[299, 19], [0, 19]]},
        {
            "mode": "off",
            "allow_heat_start": True,
            "samples": [[300, 19], [150, 19], [0, 19.1]],
        },
        {"mode": "off", "allow_heat_start": True, "setpoint_c": 22},
        {"mode": "off", "allow_heat_start": True, "step_c": 0.3},
        {"mode": "off", "allow_heat_start": True, "device_min_c": 15},
        {"mode": "off", "allow_heat_start": True, "device_max_c": 21.5},
    ],
)
def test_heat_start_keeps_existing_safety_and_evidence_limits(call, changes):
    assert call(payload([unit(**changes)]))["command"] is None


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], {}])
def test_allow_heat_start_must_be_boolean(endpoint, value):
    data = payload([unit(mode="off", allow_heat_start=value)])
    with pytest.raises(ValueError):
        planner.control(data)
    assert http(endpoint, json.dumps(data)) == (400, {"error": "request_rejected"})


def test_heat_start_competes_by_largest_comfort_violation(call):
    start = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=16,
        samples=[[300, 19], [150, 19], [0, 19]],
    )
    larger = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=16,
        samples=[[300, 17], [150, 17], [0, 17]],
    )
    assert call(payload([start, larger]))["command"]["index"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        payload(units=[]),
        payload(units=[unit()] * 257),
        payload(full_range="true"),
        payload(full_range=1),
        payload([unit(head_c=True)]),
        payload(request_id=True),
        payload(request_id="f" * 31),
        payload(request_id="g" * 32),
        payload(request_id="f" * 33),
        payload(request_id="01234567-89ab-cdef-0123-456789abcdef"),
        payload(outdoor_c=float("nan")),
        payload(outdoor_c=True),
        payload(outdoor_c=10**400),
        payload(entity_id="private"),
        payload([unit(blocked=1)]),
        payload([unit(blocked=None)]),
        payload([unit(step_c=True)]),
        payload([unit(setpoint_c=float("inf"))]),
        payload([unit(setpoint_c=10**400)]),
        payload([unit(mode="cool")]),
        payload([unit(min_c=24)]),
        payload([unit(samples=[[0, 19], [0, 18]])]),
        payload([unit(samples=[[0, 19], [-60, 18]])]),
        payload([unit(samples=[[0, None], [60, 19]])]),
        payload([unit(samples=[[0, True], [60, 19]])]),
        payload([unit(samples=[[0, "unknown"], [60, 19]])]),
        payload([unit(samples=[[0, 19, 20]])]),
        payload([unit(samples=[[0, 19]] * 513)]),
        payload([unit(mode="other"), unit(step_c=True)]),
        payload([unit(), unit(extra="private")]),
    ],
)
def test_bad_input_rejected_before_any_command(endpoint, bad):
    with pytest.raises(ValueError):
        planner.control(bad)
    assert http(endpoint, json.dumps(bad)) == (400, {"error": "request_rejected"})


def test_missing_blocked_and_request_id(endpoint):
    for field in ("blocked", "request_id"):
        data = payload()
        if field == "blocked":
            del data["units"][0][field]
        else:
            del data[field]
        with pytest.raises(ValueError):
            planner.control(data)
        assert http(endpoint, json.dumps(data))[0] == 400


def test_planner_proposal_is_independently_checked():
    data = payload([unit(samples=[[180, 25], [0, 25]])])
    validated = planner._unit(
        {k: v for k, v in data["units"][0].items() if k != "blocked"}
    )
    validated["blocked"] = False
    validated["sample_ages"] = [180, 0]
    assert planner._command(0, validated, 1) is None
    assert planner._command(0, validated, 42) is None


@pytest.mark.parametrize(
    ("body", "headers", "status"),
    [
        (b"{", None, 400),
        (b"\xff", None, 400),
        (b'{"request_id":"x","request_id":"y"}', None, 400),
        (b"[" * 1100, None, 400),
        (b"x" * 65537, None, 413),
        (b"{}", {"Content-Type": "text/plain"}, 415),
        (b"{}", {"Transfer-Encoding": "chunked"}, 400),
        (b"{}", {"Content-Length": "-1"}, 400),
    ],
    ids=["json", "utf8", "duplicate", "deep", "oversized", "type", "chunked", "length"],
)
def test_bad_http(endpoint, body, headers, status):
    assert http(endpoint, body, headers) == (status, {"error": "request_rejected"})


def test_truncated_request(endpoint):
    with socket.create_connection(endpoint, timeout=3) as sock:
        sock.sendall(
            b"POST /v1/control HTTP/1.1\r\nHost: local\r\n"
            b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{}"
        )
        sock.shutdown(socket.SHUT_WR)
        response = HTTPResponse(sock)
        response.begin()
        assert response.status == 400


def test_cycle_summary_excludes_request_ids_and_rejected_payloads(endpoint, capsys):
    assert http(endpoint, json.dumps(payload(request_id=REQUEST_ID.upper())))[1] == {
        "request_id": REQUEST_ID.upper(),
        "command": {"index": 0, "from_c": 22.0, "to_c": 22.5},
    }
    assert http(endpoint, b"private-user-value")[0] == 400
    out, err = capsys.readouterr()
    assert not out
    assert "status=proposed" in err and "request_rejected http=400" in err
    assert REQUEST_ID not in err.lower() and "private-user-value" not in err
    assert http(endpoint, None, path="/v1/health", method="GET")[0] == 200
    assert (
        http(
            endpoint,
            json.dumps(
                {
                    "outdoor_c": None,
                    "units": [{k: v for k, v in unit().items() if k != "blocked"}],
                }
            ),
            path="/v1/preview",
        )[0]
        == 200
    )


def test_standalone_import():
    paths = [
        str(Path(server.__file__).parent),
        str(Path(preview.__file__).parent),
        *sys.path,
    ]
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,sys,server; print(json.dumps(server.control(json.load(sys.stdin))))",
        ],
        input=json.dumps(payload()),
        capture_output=True,
        text=True,
        timeout=10,
        env={
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join(paths),
        },
        cwd=Path(server.__file__).parent,
        check=True,
    )
    assert json.loads(completed.stdout)["command"] == {
        "index": 0,
        "from_c": 22,
        "to_c": 22.5,
    }
    assert completed.stderr == ""


def economic_unit(action="advance", **changes):
    return unit(
        **{
            "economic_step": action,
            "setpoint_c": 22 if action == "advance" else 22.5,
            "samples": [[180, 21.5], [60, 21.4]],
            **changes,
        }
    )


@pytest.mark.parametrize(
    "action,current,target",
    [
        ("advance", 22, 22.5),
        ("advance", 20, 20.5),
        ("advance", 23.5, 24),
        ("return", 22.5, 22),
        ("return", 20.5, 20),
        ("return", 24, 23.5),
    ],
)
def test_attested_economic_step_keeps_existing_wire_shape(
    call, action, current, target
):
    data = payload([economic_unit(action, setpoint_c=current)])
    original = copy.deepcopy(data)
    expected = {
        "request_id": REQUEST_ID,
        "command": {"index": 0, "from_c": float(current), "to_c": float(target)},
    }
    assert call(data) == expected
    assert call(data) == expected  # Pure relay; HA owns the one-shot attestation.
    assert data == original


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked": True},
        {"mode": "off"},
        {"mode": "other"},
        {"step_c": 1},
        {"step_c": 0.3},
        {"step_c": None},
        {"setpoint_c": None},
        {"setpoint_c": 22.25},
        {"setpoint_c": 15.5},
        {"setpoint_c": 30.5},
        {"device_min_c": None},
        {"device_max_c": None},
        {"device_min_c": 22.25},
        {"device_max_c": 22.4},
        {"allow_heat_start": True},
        {"min_c": 15.9},
        {"max_c": 28.1},
        {"samples": []},
        {"samples": [[0, 21.4]]},
        {"samples": [[400, 21.5], [300.0001, 21.4]]},
        {"samples": [[600.0001, 21.5], [0, 21.4]], "report_interval_s": 60},
    ],
)
@pytest.mark.parametrize("action", ["advance", "return"])
def test_economic_step_cannot_bypass_device_profile_or_fresh_evidence(
    call, changes, action
):
    assert call(payload([economic_unit(action, **changes)]))["command"] is None


@pytest.mark.parametrize(
    "samples",
    [
        [[60, 21.4], [0, 21.4]],
        [[600, 21.5], [300, 21.4]],
        [[0, 21.4], [180, 21.5]],
        # The window is relative to the newest report (601 s before it).
        [[661, 19], [180, 21.5], [60, 21.4]],
        [[180, 20], [60, 20]],
    ],
)
def test_economic_advance_accepts_exact_time_and_comfort_boundaries(call, samples):
    assert call(payload([economic_unit(samples=samples)]))["command"] == {
        "index": 0,
        "from_c": 22,
        "to_c": 22.5,
    }


@pytest.mark.parametrize(
    "samples",
    [
        [[180, 21.4], [60, 21.5]],  # Last comparison rises.
        [[300, 20], [150, 22], [0, 21.9]],  # Last pair falls but whole trend rises.
        [[180, 22.1], [60, 22.1]],  # Above the comfort midpoint.
        [[180, 19.5], [60, 21.4]],  # Historical cold report in the window.
        [[180, 24.5], [60, 21.4]],  # Historical hot report in the window.
    ],
)
def test_economic_advance_requires_in_band_non_rising_lower_half(call, samples):
    assert call(payload([economic_unit(samples=samples)]))["command"] is None


@pytest.mark.parametrize(
    "samples",
    [
        [[180, 21.4], [60, 21.8]],  # Return does not require a falling trend.
        [[180, 19.5], [0, 20]],  # Latest has recovered to the exact floor.
        [[180, 25], [60, 24.2]],  # Cooling overheat: no normal correction due.
    ],
)
def test_economic_return_requires_latest_not_below_floor(call, samples):
    assert call(payload([economic_unit("return", samples=samples)]))["command"] == {
        "index": 0,
        "from_c": 22.5,
        "to_c": 22,
    }


@pytest.mark.parametrize("action,current", [("advance", 24), ("return", 20)])
def test_economic_step_uses_device_range(call, action, current):
    assert call(payload([economic_unit(action, setpoint_c=current)]))["command"][
        "to_c"
    ] == current + (0.5 if action == "advance" else -0.5)


@pytest.mark.parametrize("action", ["advance", "return"])
def test_normal_command_wins_over_economy_regardless_of_configuration_order(
    call, action
):
    assert call(payload([economic_unit(action), unit()]))["command"] == {
        "index": 1,
        "from_c": 22,
        "to_c": 22.5,
    }
    assert call(payload([unit(), economic_unit(action)]))["command"]["index"] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"blocked": True},  # A pause does not erase the cold demand.
        {"setpoint_c": 30},
        {"samples": [[180, 19.2], [0, 19.5]]},  # Already recovering but still too cold.
        {"samples": [[0, 19.5]]},  # Not enough evidence for regular control.
        {"samples": []},  # Unknown active room.
        {"samples": [[500, 21], [301, 21]]},  # Stale active room.
    ],
)
@pytest.mark.parametrize("action", ["advance", "return"])
def test_unresolved_comfort_need_or_unknown_active_room_blocks_economy(
    call, changes, action
):
    assert call(payload([economic_unit(action), unit(**changes)]))["command"] is None


@pytest.mark.parametrize("action", ["advance", "return"])
def test_economy_can_act_when_other_devices_are_within_band(call, action):
    comfortable = unit(samples=[[180, 22], [60, 22]])
    assert call(payload([comfortable, economic_unit(action)]))["command"]["index"] == 1


def test_attested_return_precedes_new_economic_advance_and_only_one_is_proposed(call):
    assert call(payload([economic_unit(), economic_unit("return")]))["command"] == {
        "index": 1,
        "from_c": 22.5,
        "to_c": 22,
    }
    assert call(payload([economic_unit(), economic_unit()]))["command"]["index"] == 0


def test_regular_heat_start_is_not_replaced_by_an_economic_move(call):
    starting = unit(
        mode="off",
        allow_heat_start=True,
        setpoint_c=16,
        samples=[[300, 19], [150, 19], [0, 19]],
    )
    assert call(payload([economic_unit(), starting]))["command"] == {
        "index": 1,
        "from_c": 16,
        "to_c": 22,
        "hvac_mode": "heat",
    }


@pytest.mark.parametrize("action", ["advance", "return"])
def test_economic_flag_does_not_change_existing_normal_paths(call, action):
    ordinary = payload([unit(economic_step=action)])
    assert call(ordinary) == call(payload([unit()]))


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        False,
        0,
        1,
        "Advance",
        "RETURN",
        "advance ",
        "",
        [],
        {},
        float("nan"),
    ],
)
def test_malformed_economic_step_rejects_whole_request_before_normal_action(
    endpoint, value
):
    data = payload([unit(), economic_unit(economic_step=value)])
    with pytest.raises(ValueError):
        planner.control(data)
    assert http(endpoint, json.dumps(data)) == (400, {"error": "request_rejected"})


def test_economic_unit_does_not_add_preview_fields_or_change_preview_validation(
    endpoint,
):
    data = {
        "outdoor_c": None,
        "units": [{k: v for k, v in economic_unit().items() if k != "blocked"}],
    }
    assert http(endpoint, json.dumps(data), path="/v1/preview")[0] == 400


@pytest.mark.parametrize("action", ["advance", "return"])
def test_off_peer_with_passive_solar_gain_does_not_veto_economy(call, action):
    passive = unit(mode="off", samples=[[180, 25], [0, 26]])
    assert call(payload([economic_unit(action), passive]))["command"]["index"] == 0


@pytest.mark.parametrize(
    "samples", [[], [[500, 19], [301, 19]], [[500, 25], [301, 26]]]
)
@pytest.mark.parametrize("allowed_start", [False, True])
def test_stale_off_peer_cannot_block_attested_return(call, samples, allowed_start):
    peer = unit(mode="off", allow_heat_start=allowed_start, samples=samples)
    assert call(payload([peer, economic_unit("return")]))["command"] == {
        "index": 1,
        "from_c": 22.5,
        "to_c": 22,
    }


def test_no_economic_attestation_does_not_add_any_direction_evaluation():
    quiet = unit(samples=[[180, 22], [60, 22]])
    with patch.object(
        planner, "_direction", side_effect=AssertionError("unexpected direction check")
    ):
        assert planner.control(payload([quiet]))["command"] is None


def test_economic_guard_does_not_call_direction_for_an_off_peer():
    passive = unit(mode="off", samples=[[180, 25], [0, 26]])
    with patch.object(
        planner, "_direction", side_effect=AssertionError("unexpected direction check")
    ):
        assert (
            planner.control(payload([economic_unit("return"), passive]))["command"][
                "index"
            ]
            == 0
        )


def test_advance_needs_sixty_seconds_but_attested_return_can_use_two_fresh_reports(
    call,
):
    samples = [[30, 21.5], [0, 21.4]]
    assert call(payload([economic_unit(samples=samples)]))["command"] is None
    assert call(payload([economic_unit("return", samples=samples)]))["command"] == {
        "index": 0,
        "from_c": 22.5,
        "to_c": 22,
    }


def test_legacy_band_cap_keeps_peers_available(call):
    hot = unit(setpoint_c=20, samples=[[90, 25], [0, 25]])
    cold = unit(setpoint_c=24, setpoint_margin_c=2)
    data = payload([hot, cold, unit(samples=[[90, 19.8], [0, 19.8]])])
    data.pop("full_range", None)
    assert call(data)["command"] == {"index": 2, "from_c": 22, "to_c": 22.5}
    assert call(dict(data, full_range=False)) == call(data)
    assert call(dict(data, full_range=True))["command"] == {
        "index": 0,
        "from_c": 20,
        "to_c": 19.5,
    }


def test_satisfied_head_and_warm_head_recovery(call):
    hot = unit(setpoint_c=20, head_c=21, samples=[[90, 25], [0, 25]])
    assert call(payload([hot]))["command"] is None
    assert call(payload([dict(hot, head_c=None)]))["command"]["to_c"] == 19.5
    assert call(payload([dict(hot, head_c=20.9)]))["command"]["to_c"] == 19.5
    assert (
        call(payload([unit(setpoint_c=25, samples=[[90, 22.5], [0, 23]])]))["command"]
        is None
    )

    falling = unit(setpoint_c=19, samples=[[90, 21.2], [0, 21]])
    assert call(payload([dict(falling, head_c=19.2)]))["command"] is None
    assert call(payload([dict(falling, head_c=19.5)]))["command"]["to_c"] == 19.5


@pytest.mark.parametrize("room,current,target", [(20, 18, 18.5), (24, 25, 24.5)])
def test_legacy_setpoint_returns_toward_band(call, room, current, target):
    data = payload(
        [
            unit(
                min_c=21.5,
                max_c=23,
                setpoint_c=current,
                samples=[[90, room], [0, room]],
            )
        ]
    )
    del data["full_range"]
    assert call(data)["command"] == {"index": 0, "from_c": current, "to_c": target}
