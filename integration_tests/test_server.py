import http.client
import json
import socket
import threading
import copy
import subprocess
import sys
import os
import queue
import re
from pathlib import Path

import pytest

from app import server


@pytest.fixture
def endpoint():
    with server.Server(("127.0.0.1", 0), server.Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        yield httpd.server_address
        httpd.shutdown()
        thread.join()


def request(endpoint, body=None, method="POST", path="/v1/assess", headers=None):
    connection = http.client.HTTPConnection(*endpoint, timeout=3)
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


def payload(**changes):
    return dict(
        outdoor_c=1.0,
        humidity_pct=100.0,
        units=[
            dict(room_c=room, min_c=20.0, max_c=24.0)
            for room in (19.0, 20.0, 24.0, 25.0, None)
        ],
        **changes,
    )


def test_health(endpoint):
    assert request(endpoint, method="GET", path="/v1/health") == (
        200,
        {
            "service": "climatiq",
            "api": 1,
            "full_range": True,
            "heat_start": True,
            "economic_step": True,
            "report_interval": True,
        },
    )


def test_assess_once(endpoint, monkeypatch):
    original = server.defrost_rate_per_run_h
    calls = []

    def rate(*args):
        calls.append(args)
        return original(*args)

    monkeypatch.setattr(server, "defrost_rate_per_run_h", rate)
    status, data = request(endpoint, json.dumps(payload()))
    assert status == 200
    assert data == {
        "comfort": ["below", "within", "within", "above", "unknown"],
        "defrost_per_hour": 0.58,
    }
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("outdoor", "humidity", "rate"),
    [(None, None, None), (1, None, 0.58), (5, 100, 0.0), (1, 80, 0.0), (3, 90, 0.145)],
)
def test_model(endpoint, outdoor, humidity, rate):
    data = payload()
    data.update(outdoor_c=outdoor, humidity_pct=humidity)
    status, result = request(endpoint, json.dumps(data))
    assert status == 200
    assert result["defrost_per_hour"] == rate


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        True,
        {"outdoor_c": True, "humidity_pct": None, "units": []},
        {"outdoor_c": None, "humidity_pct": 101, "units": []},
        {"outdoor_c": None, "humidity_pct": "90", "units": []},
        {"outdoor_c": None, "humidity_pct": None, "units": [{}]},
        {
            "outdoor_c": None,
            "humidity_pct": None,
            "units": [dict(room_c=1, min_c=3, max_c=2)],
        },
        {
            "outdoor_c": None,
            "humidity_pct": None,
            "units": [dict(room_c=1, min_c=2, max_c=3)] * 257,
        },
    ],
)
def test_invalid_schema(endpoint, bad):
    assert request(endpoint, json.dumps(bad))[0] == 400


@pytest.mark.parametrize(
    "body",
    [
        b"\xff",
        b"{",
        b"[]",
        b'{"x":1,"x":2}',
        b'{"outdoor_c":NaN,"humidity_pct":null,"units":[]}',
        b'{"outdoor_c":1e999,"humidity_pct":null,"units":[]}',
        b"[" * 1100,
    ],
)
@pytest.mark.parametrize("path", ["/v1/assess", "/v1/preview", "/v1/fan"])
def test_invalid_json(endpoint, body, path):
    assert request(endpoint, body, path=path)[0] == 400


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Type": "application/json", "Content-Encoding": "gzip"}, 415),
        ({"Content-Length": "65537"}, 413),
        ({"Content-Length": "-1"}, 400),
        ({"Content-Length": "1,1"}, 400),
        ({"Transfer-Encoding": "chunked"}, 400),
    ],
)
@pytest.mark.parametrize("path", ["/v1/assess", "/v1/preview", "/v1/fan"])
def test_headers(endpoint, headers, status, path):
    assert request(endpoint, b"{}", headers=headers, path=path)[0] == status


@pytest.mark.parametrize(
    ("headers", "body", "status"),
    [
        ("", b"", 411),
        ("Content-Length: 2\r\nContent-Length: 2\r\n", b"{}", 400),
        ("Content-Length: 20\r\nContent-Type: application/json\r\n", b"{}", 400),
    ],
)
@pytest.mark.parametrize("path", ["/v1/assess", "/v1/fan"])
def test_raw_framing(endpoint, headers, body, status, path):
    with socket.create_connection(endpoint, timeout=3) as sock:
        sock.sendall(
            f"POST {path} HTTP/1.1\r\nHost: local\r\n".encode()
            + headers.encode()
            + b"\r\n"
            + body
        )
        sock.shutdown(socket.SHUT_WR)
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == status
        assert json.loads(response.read()) == {"error": "request_rejected"}


def test_routes_emit_redacted_errors(endpoint, capsys):
    assert request(endpoint, method="GET", path="/secret-user-value")[0] == 404
    assert request(endpoint, method="DELETE")[0] == 501
    assert request(endpoint, b"secret-user-value")[0] == 400
    out, err = capsys.readouterr()
    assert out == ""
    assert "secret-user-value" not in err
    assert "request_rejected http=404" in err
    assert "request_rejected http=501" in err
    assert "request_rejected http=400" in err


@pytest.mark.parametrize("path", ["/v1/assess", "/v1/fan"])
def test_body_timeout(endpoint, monkeypatch, path):
    monkeypatch.setattr(server, "TIMEOUT", 0.1)
    with socket.create_connection(endpoint, timeout=3) as sock:
        sock.sendall(
            (
                f"POST {path} HTTP/1.1\r\nHost: local\r\n"
                "Content-Type: application/json\r\nContent-Length: 20\r\n\r\n{"
            ).encode()
        )
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 408


def test_empty_units_and_unknown_keys(endpoint):
    data = dict(outdoor_c=None, humidity_pct=None, units=[])
    assert request(endpoint, json.dumps(data))[0] == 400
    data = payload()
    data["extra"] = 1
    assert request(endpoint, json.dumps(data))[0] == 400


def preview_unit(**changes):
    unit = dict(
        min_c=20,
        max_c=24,
        mode="heat",
        samples=[[600, 19], [0, 19]],
        setpoint_c=22,
        device_min_c=16,
        device_max_c=30,
        step_c=0.5,
    )
    unit.update(changes)
    return unit


def preview_request(endpoint, units=None, outdoor=5):
    return request(
        endpoint,
        json.dumps(
            {
                "outdoor_c": outdoor,
                "units": [preview_unit()] if units is None else units,
            }
        ),
        path="/v1/preview",
    )


def test_preview_single_and_stateless(endpoint):
    expected = (200, {"units": [{"reason": "cold_step", "setpoint_c": 23.0}]})
    assert preview_request(endpoint) == expected
    assert preview_request(endpoint) == expected
    status, data = preview_request(
        endpoint, [preview_unit(setpoint_c=None)], outdoor=None
    )
    assert status == 200
    assert data == {"units": [{"reason": "initialize_setpoint", "setpoint_c": 22.5}]}


def test_preview_midpoint_and_no_mutation():
    from app.preview import preview

    data = {
        "outdoor_c": None,
        "units": [
            preview_unit(min_c=18, max_c=22, setpoint_c=None, samples=[[0, 20.2]])
        ],
    }
    original = copy.deepcopy(data)
    assert preview(data) == {
        "units": [{"reason": "initialize_setpoint", "setpoint_c": 20.0}]
    }
    assert data == original


def test_preview_matches_original_regulator():
    from dataclasses import replace
    from datetime import timedelta
    from app.preview import NOW, preview
    from app.room_regulator import (
        RegulatorConfig,
        RoomInput,
        RoomState,
        RoomTarget,
        regulate,
    )

    for mode in ("heat", "off"):
        for samples in (
            [[0, 19]],
            [[0, 21.5]],
            [[0, 23]],
            [[600, 21], [0, 23]],
            [[1801, 21]],
            [],
        ):
            for current in (None, 16, 21.5, 22, 30):
                unit = preview_unit(mode=mode, samples=samples, setpoint_c=current)
                cfg = RegulatorConfig(hold_low_k=6, hold_high_k=8)
                target = RoomTarget(22, 20, "heat", "fixed:1")
                inp = RoomInput(
                    NOW,
                    tuple(
                        (NOW - timedelta(seconds=age), temp) for age, temp in samples
                    ),
                    5,
                    current,
                    mode == "heat",
                    None,
                    (16, 30),
                    1,
                    1,
                    False,
                    None,
                )
                decision, state = regulate(cfg, target, inp, RoomState())
                # Only upward votes carry over in the snapshot model. Give the
                # live controller a second reading after a typical poll interval.
                if state.pending_direction == "up" and decision.setpoint_c == current:
                    later = NOW + timedelta(seconds=63)
                    follow_up = replace(
                        inp, now=later, temps=(*inp.temps, (later, inp.temps[-1][1]))
                    )
                    decision, _ = regulate(cfg, target, follow_up, state)
                expected = decision.setpoint_c
                if decision.hvac != "heat" or decision.reason == "stale_sensor":
                    expected = None
                assert preview({"outdoor_c": 5, "units": [unit]}) == {
                    "units": [{"reason": decision.reason, "setpoint_c": expected}]
                }


def test_preview_multi_heterogeneous_profiles(endpoint):
    # Local labels are deliberately absent from the wire contract.
    profiles = {
        "renamed room Z": preview_unit(
            min_c=18, max_c=22, setpoint_c=None, step_c=1, samples=[[0, 20.2]]
        ),
        "unrelated room A": preview_unit(
            min_c=23,
            max_c=25,
            setpoint_c=None,
            device_min_c=18.2,
            device_max_c=27.8,
            step_c=0.3,
            samples=[[0, 24.2]],
        ),
        "third room": preview_unit(mode="off", samples=[[0, 25]]),
    }
    units = list(profiles.values())
    status, data = preview_request(endpoint, units)
    assert status == 200
    assert data["units"] == [
        preview_request(endpoint, [unit])[1]["units"][0] for unit in units
    ]
    assert data["units"][0]["setpoint_c"] == 20
    assert data["units"][1]["setpoint_c"] is not None
    assert data["units"][2]["setpoint_c"] is None
    assert preview_request(endpoint, list(reversed(units)))[1]["units"] == list(
        reversed(data["units"])
    )


@pytest.mark.parametrize("mode", ["heat", "off"])
def test_preview_other_blocks_entire_outdoor_unit(endpoint, mode):
    units = [preview_unit(mode=mode, setpoint_c=None), preview_unit(mode="other")]
    assert preview_request(endpoint, units) == (
        200,
        {
            "units": [
                {"reason": "mode_conflict", "setpoint_c": None},
                {"reason": "mode_conflict", "setpoint_c": None},
            ]
        },
    )


@pytest.mark.parametrize("samples", [[], [[1800.001, 19]], [[3600, 25], [1801, 19]]])
def test_preview_stale_never_proposes(endpoint, samples):
    assert preview_request(endpoint, [preview_unit(samples=samples)])[1] == {
        "units": [{"reason": "stale_sensor", "setpoint_c": None}]
    }


def test_preview_age_boundary_and_order(endpoint):
    unit = preview_unit(samples=[[1800, 19]], setpoint_c=None)
    assert preview_request(endpoint, [unit])[1]["units"][0]["setpoint_c"] is not None
    unit = preview_unit(samples=[[600, 21], [0, 21.5], [300, 21.2]])
    original = preview_request(endpoint, [unit])
    unit["samples"].reverse()
    assert preview_request(endpoint, [unit]) == original


@pytest.mark.parametrize("field", ["device_min_c", "device_max_c", "step_c"])
def test_preview_missing_device_values(endpoint, field):
    assert preview_request(endpoint, [preview_unit(**{field: None})]) == (
        200,
        {"units": [{"reason": "missing_device_data", "setpoint_c": None}]},
    )


def test_preview_no_usable_grid(endpoint):
    assert preview_request(
        endpoint, [preview_unit(device_min_c=16, device_max_c=16.1)]
    )[1] == {"units": [{"reason": "no_setpoint_in_range", "setpoint_c": None}]}
    assert preview_request(endpoint, [preview_unit(step_c=1e-300)])[1] == {
        "units": [{"reason": "invalid_grid", "setpoint_c": None}]
    }


@pytest.mark.parametrize(
    "low,high,step",
    [(16, 30, 1), (16, 24.2, 0.5), (18.2, 27.8, 0.3), (16.1, 29.9, 0.1)],
)
def test_preview_grid_and_bounds(endpoint, low, high, step):
    from decimal import Decimal

    for current in (None, low, high, low + 0.17, 100):
        status, data = preview_request(
            endpoint,
            [
                preview_unit(
                    device_min_c=low, device_max_c=high, step_c=step, setpoint_c=current
                )
            ],
        )
        assert status == 200
        value = data["units"][0]["setpoint_c"]
        if value is not None:
            assert low <= value <= high
            assert (Decimal(str(value)) - Decimal(str(low))) % Decimal(str(step)) == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"min_c": None},
        {"min_c": True},
        {"max_c": "24"},
        {"min_c": 24},
        {"mode": None},
        {"mode": "cool"},
        {"mode": []},
        {"step_c": 0},
        {"step_c": -1},
        {"step_c": True},
        {"device_min_c": 30},
        {"setpoint_c": float("inf")},
        {"samples": None},
        {"samples": [[-1, 20]]},
        {"samples": [[True, 20]]},
        {"samples": [[0, None]]},
        {"samples": [[0, False]]},
        {"samples": [[0, 20, 1]]},
        {"samples": [[0, 20], [0, 21]]},
        {"samples": [[1e100, 20]]},
        {"samples": [[i, 20] for i in range(513)]},
        {"name": "secret-room"},
    ],
)
def test_preview_invalid_unit(endpoint, changes):
    assert preview_request(endpoint, [preview_unit(**changes)])[0] == 400


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"outdoor_c": None, "units": []},
        {"outdoor_c": None, "units": [preview_unit()] * 257},
        {"outdoor_c": True, "units": [preview_unit()]},
        {"outdoor_c": None, "units": [preview_unit()], "name": "secret"},
        {"outdoor_c": None, "units": [{"mode": "heat"}]},
    ],
)
def test_preview_invalid_schema(endpoint, bad):
    assert request(endpoint, json.dumps(bad), path="/v1/preview")[0] == 400


def test_preview_validates_even_when_group_blocked(endpoint):
    assert (
        preview_request(endpoint, [preview_unit(mode="other"), preview_unit(step_c=0)])[
            0
        ]
        == 400
    )


def test_preview_no_names_or_logs(endpoint, capsys):
    status, data = preview_request(endpoint)
    assert status == 200
    assert set(data) == {"units"}
    assert set(data["units"][0]) == {"reason", "setpoint_c"}
    assert capsys.readouterr() == ("", "")


def test_preview_standalone_import(tmp_path):
    # Same sibling-import path as `python3 server.py`, without binding a port.
    from zipfile import ZipFile
    from scripts.package_ha import APP, ROOT

    # Stage in pytest's temporary directory; never modify repository dist/.
    archive = tmp_path / "app.zip"
    with ZipFile(archive, "w") as bundle:
        for name in APP:
            bundle.write(ROOT / "app" / name, "climatiq/" + name)
        # Packaging is integrated separately; exercise the new Docker sibling
        # import now without changing the packaging manifest in this task.
        if "fan.py" not in APP:
            bundle.write(ROOT / "app/fan.py", "climatiq/fan.py")
    with ZipFile(archive) as bundle:
        bundle.extractall(tmp_path)
    directory = tmp_path / "climatiq"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,sys,server; print(json.dumps(server.preview(json.load(sys.stdin))))",
        ],
        cwd=directory,
        env={"PYTHONDONTWRITEBYTECODE": "1"},
        input=json.dumps({"outdoor_c": None, "units": [preview_unit()]}),
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "units": [{"reason": "cold_step", "setpoint_c": 23.0}]
    }


def control_payload(units=None):
    return {
        "full_range": True,
        "request_id": "abcdef0123456789abcdef0123456789",
        "outdoor_c": 5,
        "units": units if units is not None else [dict(preview_unit(), blocked=False)],
    }


def control_request(endpoint, units=None, headers=None):
    return request(
        endpoint,
        json.dumps(control_payload(units)),
        path="/v1/control",
        headers={"Content-Type": "application/json", **(headers or {})},
    )


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, "proposed"),
        ({"blocked": True}, "blocked"),
        ({"samples": [[1800, 22]]}, "hold"),
    ],
)
def test_last_known_logs_real_age_without_fresh_confirmation(
    endpoint, capsys, changes, expected
):
    item = {
        **preview_unit(),
        "blocked": False,
        "last_known": True,
        "samples": [[1500, 18], [900.25, 19]],
        **changes,
    }
    capsys.readouterr()
    status, result = control_request(endpoint, [item])
    assert status == 200
    assert (result["command"] is not None) == (expected == "proposed")
    err = capsys.readouterr().err
    assert f"status={expected}" in err
    assert "last_known=true" in err
    age = "1800" if expected == "hold" else "900.25"
    assert f"sample_age_s={age}" in err
    assert "confirmed" not in err and "insufficient_data" not in err


def test_last_known_not_logged_for_ordinary_request(endpoint, capsys):
    capsys.readouterr()
    assert control_request(endpoint)[0] == 200
    assert "last_known=" not in capsys.readouterr().err


def test_assess_summary_only_and_health_no_spam(endpoint, capsys):
    capsys.readouterr()
    for _ in range(3):
        assert request(endpoint, method="GET", path="/v1/health")[0] == 200
    assert capsys.readouterr() == ("", "")
    assert request(endpoint, json.dumps(payload()))[0] == 200
    out, err = capsys.readouterr()
    lines = err.splitlines()
    assert out == "" and len(lines) == 1
    assert re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ assess ", lines[0])
    assert "outdoor_c=1" in err and "units=5" in err
    assert (
        "below=1" in err
        and "within=2" in err
        and "above=1" in err
        and "unknown=1" in err
    )
    assert "unit=" not in err


@pytest.mark.parametrize(
    "mode,expected",
    [
        (None, "plan"),
        ("shadow", "shadow"),
        ("native", "native"),
        ("SHADOW", "plan"),
        ("secret-room", "plan"),
    ],
)
def test_control_mode_whitelist_and_proposal_logs(endpoint, capsys, mode, expected):
    capsys.readouterr()
    headers = {} if mode is None else {"X-ClimatIQ-Mode": mode}
    status, data = control_request(endpoint, headers=headers)
    assert status == 200
    assert data["command"] == {"index": 0, "from_c": 22, "to_c": 22.5}
    out, err = capsys.readouterr()
    assert out == ""
    assert f"control mode={expected} outdoor_c=5 units=1 proposed=1" in err
    assert "unit=1 room_c=19 min_c=20 max_c=24 setpoint_c=22 status=proposed" in err
    assert "hvac=heat sample_age_s=0 from_c=22 to_c=22.5" in err
    assert control_payload()["request_id"] not in err
    assert "secret-room" not in err and "confirmed" not in err


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"blocked": True}, "blocked"),
        ({"mode": "off"}, "not_heating"),
        ({"mode": "other"}, "conflict"),
        ({"samples": []}, "insufficient_data"),
        ({"samples": [[0, 19]]}, "insufficient_data"),
        ({"samples": [[30, 19], [0, 19]]}, "insufficient_data"),
        # Older than 1.5 report intervals: no longer fresh.
        ({"samples": [[1200, 19], [901, 19]]}, "insufficient_data"),
        (
            {"samples": [[600, 19], [301, 19]], "report_interval_s": 60},
            "insufficient_data",
        ),
        ({"samples": [[60, 22], [0, 22]]}, "hold"),
    ],
)
def test_control_statuses_do_not_invent_confirmation(
    endpoint, capsys, changes, expected
):
    capsys.readouterr()
    unit = {**preview_unit(), "blocked": False, **changes}
    assert control_request(endpoint, [unit])[0] == 200
    err = capsys.readouterr().err
    assert f"status={expected}" in err
    assert "readback_reported" not in err and "confirmed" not in err


def test_conflict_logged_for_all_units_and_latest_sample_not_input_order(
    endpoint, capsys
):
    capsys.readouterr()
    units = [
        {**preview_unit(samples=[[0, 18], [120, 19], [60, 18.5]]), "blocked": False},
        {**preview_unit(mode="other"), "blocked": False},
    ]
    assert control_request(endpoint, units)[1]["command"] is None
    err = capsys.readouterr().err
    assert "conflict=2" in err
    assert "unit=1 room_c=18" in err and err.count("status=conflict") == 2


def test_heat_start_is_only_a_proposal(endpoint, capsys, monkeypatch):
    command = {"index": 0, "from_c": 20, "to_c": 22, "hvac_mode": "heat"}
    monkeypatch.setattr(
        server,
        "control",
        lambda data: {"request_id": data["request_id"], "command": command},
    )
    capsys.readouterr()
    status, result = control_request(endpoint)
    assert status == 200 and result["command"] == command
    err = capsys.readouterr().err
    assert "status=heat_start_proposed" in err and "from_c=20 to_c=22" in err
    assert "confirmed" not in err


@pytest.mark.parametrize("action", [None, "setpoint", "prepare_heat", "start_heat"])
@pytest.mark.parametrize(
    "outcome,observed", [("confirmed", 22.5), ("changed", 23), ("timeout", None)]
)
def test_readback_whitelist_and_action_are_explicit(
    endpoint, capsys, action, outcome, observed
):
    item = {"unit": 1, "result": outcome, "requested_c": 22.5, "observed_c": observed}
    if action is not None:
        item["action"] = action
    capsys.readouterr()
    assert (
        control_request(endpoint, headers={"X-ClimatIQ-Readback": json.dumps([item])})[
            0
        ]
        == 200
    )
    err = capsys.readouterr().err
    assert (
        f"readback_reported mode=plan unit=1 result={outcome} action={action or 'setpoint'}"
        in err
    )
    assert (
        "requested_c=22.5 observed_c="
        + ("unknown" if observed is None else str(observed))
        in err
    )
    if action is None:
        assert "action=start_heat" not in err


@pytest.mark.parametrize(
    "value",
    [
        "private-token",
        "[" * 1100,
        "x" * 8193,
        "{}",
        "null",
        "[NaN]",
        '[{"unit":1,"unit":1,"result":"confirmed","requested_c":22,"observed_c":22}]',
        json.dumps(
            [{"unit": 0, "result": "confirmed", "requested_c": 22, "observed_c": 22}]
        ),
        json.dumps(
            [{"unit": True, "result": "confirmed", "requested_c": 22, "observed_c": 22}]
        ),
        json.dumps(
            [{"unit": 2, "result": "confirmed", "requested_c": 22, "observed_c": 22}]
        ),
        json.dumps(
            [
                {
                    "unit": 1,
                    "result": "private-token",
                    "requested_c": 22,
                    "observed_c": 22,
                }
            ]
        ),
        json.dumps(
            [{"unit": 1, "result": "confirmed", "requested_c": True, "observed_c": 22}]
        ),
        json.dumps(
            [
                {
                    "unit": 1,
                    "result": "confirmed",
                    "requested_c": 22,
                    "observed_c": "private-token",
                }
            ]
        ),
        json.dumps(
            [
                {
                    "unit": 1,
                    "result": "confirmed",
                    "requested_c": 22,
                    "observed_c": float("inf"),
                }
            ]
        ),
        json.dumps(
            [
                {
                    "unit": 1,
                    "result": "confirmed",
                    "requested_c": 22,
                    "observed_c": 22,
                    "name": "private-token",
                }
            ]
        ),
        json.dumps(
            [
                {
                    "unit": 1,
                    "result": "confirmed",
                    "requested_c": 22,
                    "observed_c": 22,
                    "action": "private-token",
                }
            ]
        ),
    ],
)
def test_invalid_readback_never_changes_http_result_or_leaks(endpoint, capsys, value):
    expected = control_request(endpoint)
    capsys.readouterr()
    assert control_request(endpoint, headers={"X-ClimatIQ-Readback": value}) == expected
    err = capsys.readouterr().err
    assert "readback_ignored reason=invalid_header" in err
    assert "private-token" not in err and "readback_reported" not in err


def test_duplicate_readback_unit_rejects_entire_header(endpoint, capsys):
    item = {"unit": 1, "result": "confirmed", "requested_c": 22, "observed_c": 22}
    capsys.readouterr()
    units = [{**preview_unit(), "blocked": False}] * 2
    assert (
        control_request(
            endpoint, units, {"X-ClimatIQ-Readback": json.dumps([item, item])}
        )[0]
        == 200
    )
    err = capsys.readouterr().err
    assert "readback_reported" not in err and "readback_ignored" in err


def test_duplicate_headers_use_neutral_mode_and_ignore_readback(endpoint, capsys):
    body = json.dumps(control_payload()).encode()
    item = json.dumps(
        [{"unit": 1, "result": "confirmed", "requested_c": 22, "observed_c": 22}]
    )
    capsys.readouterr()
    with socket.create_connection(endpoint, timeout=3) as sock:
        sock.sendall(
            (
                "POST /v1/control HTTP/1.0\r\nHost: private-host\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nX-ClimatIQ-Mode: shadow\r\nX-ClimatIQ-Mode: native\r\n"
                f"X-ClimatIQ-Readback: {item}\r\nX-ClimatIQ-Readback: {item}\r\n\r\n"
            ).encode()
            + body
        )
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 200
        response.read()
    err = capsys.readouterr().err
    assert "control mode=plan" in err and "readback_ignored" in err
    assert "private-host" not in err


def test_logging_failure_does_not_change_api(endpoint, monkeypatch):
    class BrokenStderr:
        def write(self, text):
            raise OSError("private-sink")

    expected = control_request(endpoint)
    monkeypatch.setattr(server.sys, "stderr", BrokenStderr())
    assert control_request(endpoint) == expected
    assert request(endpoint, b"private-token")[0] == 400


def test_subprocess_logs_are_flushed_while_running_and_pipes_are_drained():
    code = """
import signal
from app.server import Handler, Server
signal.signal(signal.SIGTERM, signal.default_int_handler)
with Server(('127.0.0.1', 0), Handler) as server:
    print(server.server_address[1], flush=True)
    try:
        server.serve_forever(poll_interval=0.02)
    except KeyboardInterrupt:
        pass
"""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONUNBUFFERED", None)
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=Path(server.__file__).resolve().parents[1],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    stdout, stderr = queue.Queue(), queue.Queue()

    def drain(pipe, destination):
        for line in iter(pipe.readline, b""):
            destination.put(line.decode())
        pipe.close()

    readers = [
        threading.Thread(target=drain, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        endpoint = ("127.0.0.1", int(stdout.get(timeout=5)))
        assert "startup api=1" in stderr.get(timeout=5)
        assert process.poll() is None
        assert (
            request(endpoint, method="GET", path="/v1/health")[1]["heat_start"] is True
        )
        with pytest.raises(queue.Empty):
            stderr.get(timeout=0.1)
        assert request(endpoint, json.dumps(payload()))[0] == 200
        assert "assess mode=assess" in stderr.get(timeout=5)
        readback = json.dumps(
            [
                {
                    "unit": 1,
                    "result": "confirmed",
                    "requested_c": 22.5,
                    "observed_c": 22.5,
                    "action": "setpoint",
                }
            ]
        )
        assert (
            control_request(
                endpoint,
                headers={"X-ClimatIQ-Mode": "shadow", "X-ClimatIQ-Readback": readback},
            )[0]
            == 200
        )
        lines = [stderr.get(timeout=5) for _ in range(3)]
        assert "control mode=shadow" in lines[0]
        assert "status=proposed" in lines[1]
        assert "readback_reported" in lines[2] and "action=setpoint" in lines[2]
        # Generate more than a pipe buffer while readers continuously drain both
        # pipes. Logging must not deadlock an HTTP request or process shutdown.
        for _ in range(3):
            assert (
                control_request(endpoint, [{**preview_unit(), "blocked": False}] * 128)[
                    0
                ]
                == 200
            )
        assert process.poll() is None
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=2)
    assert process.returncode == 0


def test_http_economy(endpoint, capsys):
    data = {
        "slots": [
            {"price": 0.05 if i == 0 else 0.6, "outdoor_c": 4, "solar_kw": 0}
            for i in range(5)
        ],
        "export_eur_kwh": None,
        "units": [
            {
                "room_c": 21.1,
                "min_c": 21,
                "max_c": 22,
                "forecast_30_c": 21,
                "forecast_60_c": 20.9,
                "power_kw": 1.2,
                "loss_k_h": 0.4,
            }
        ],
    }
    status, result = request(endpoint, json.dumps(data), path="/v1/economy")
    assert status == 200 and result["decisions"][0]["action"] == "advance"
    assert "saving_eur=" in capsys.readouterr().err
    data["units"][0]["climate"] = "climate.private"
    assert request(endpoint, json.dumps(data), path="/v1/economy")[0] == 400


def fan_payload(**changes):
    return {
        "min_c": 21.5,
        "max_c": 22.5,
        "setpoint_c": 24,
        "samples": [[900, 21], [600, 21], [300, 21], [0, 21]],
        "assist": True,
        "explore": False,
        **changes,
    }


def test_http_fan_real_planner_and_private_summary(endpoint, capsys):
    data = fan_payload()
    capsys.readouterr()
    expected = server.fan_plan(copy.deepcopy(data))
    assert expected["action"] == "assist"
    assert set(expected) == {"action", "reason"}
    assert re.fullmatch(r"[a-z]+(?:_[a-z]+)*", expected["reason"])
    for _ in range(2):
        assert request(endpoint, json.dumps(data), path="/v1/fan") == (200, expected)
    out, err = capsys.readouterr()
    assert out == ""
    lines = err.splitlines()
    assert len(lines) == 2
    for line in lines:
        assert re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ fan action=assist reason="
            + expected["reason"],
            line,
        )


@pytest.mark.parametrize("action", ["assist", "explore", "hold"])
def test_http_fan_dispatch_preserves_exact_response(endpoint, monkeypatch, action):
    calls = []
    result = {"action": action, "reason": "synthetic_reason"}

    def plan(data):
        calls.append(data)
        return result

    monkeypatch.setattr(server, "fan_plan", plan)
    data = fan_payload()
    assert request(endpoint, json.dumps(data), path="/v1/fan") == (200, result)
    assert calls == [data]


@pytest.mark.parametrize(
    "changes",
    [
        {"min_c": None},
        {"min_c": True},
        {"max_c": "22.5"},
        {"min_c": 22.5},
        {"setpoint_c": None},
        {"setpoint_c": False},
        {"setpoint_c": float("inf")},
        {"assist": 1},
        {"assist": None},
        {"explore": "false"},
        {"explore": None},
        {"samples": None},
        {"samples": [[0, True]]},
        {"samples": [[False, 21]]},
        {"samples": [[-1, 21]]},
        {"samples": [[3601, 21]]},
        {"samples": [[0, None]]},
        {"samples": [[0, 21, 22]]},
        {"samples": [[0, 21], [0, 21]]},
        {"samples": [[0, 21], [300, 21]]},
        {"samples": [[i, 21] for i in range(240, -1, -1)]},
        {"entity_id": "climate.private_synthetic"},
    ],
)
def test_http_fan_rejects_malformed_without_payload_logs(endpoint, capsys, changes):
    capsys.readouterr()
    assert request(endpoint, json.dumps(fan_payload(**changes)), path="/v1/fan") == (
        400,
        {"error": "request_rejected"},
    )
    out, err = capsys.readouterr()
    assert out == ""
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ request_rejected http=400\n", err
    )


@pytest.mark.parametrize("data", [None, [], {}, True])
def test_http_fan_requires_exact_root(endpoint, data):
    assert request(endpoint, json.dumps(data), path="/v1/fan")[0] == 400


@pytest.mark.parametrize("field", list(fan_payload()))
def test_http_fan_requires_all_fields(endpoint, field):
    data = fan_payload()
    del data[field]
    assert request(endpoint, json.dumps(data), path="/v1/fan")[0] == 400


def test_http_fan_get_is_not_supported(endpoint):
    assert request(endpoint, method="GET", path="/v1/fan")[0] == 404


def test_http_fan_accepts_maximum_sample_count(endpoint):
    data = fan_payload(samples=[[age, 21] for age in range(3585, -1, -15)])
    assert len(data["samples"]) == 240
    assert request(endpoint, json.dumps(data), path="/v1/fan") == (
        200,
        server.fan_plan(data),
    )


@pytest.mark.parametrize(
    "changes,action",
    [
        ({"assist": False}, "hold"),
        (
            {
                "assist": False,
                "explore": True,
                "samples": [[900, 21.75], [600, 21.75], [300, 21.75], [0, 21.75]],
            },
            "explore",
        ),
        ({"samples": [[1651, 21], [1351, 21], [1051, 21], [751, 21]]}, "hold"),
    ],
)
def test_http_fan_real_hold_and_explore(endpoint, changes, action):
    data = fan_payload(**changes)
    status, result = request(endpoint, json.dumps(data), path="/v1/fan")
    assert status == 200
    assert result == server.fan_plan(data)
    assert result["action"] == action


def test_fan_docker_sibling_import():
    data = fan_payload()
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,sys,server; print(json.dumps(server.fan_plan(json.load(sys.stdin))))",
        ],
        cwd=Path(server.__file__).parent,
        env={"PYTHONDONTWRITEBYTECODE": "1"},
        input=json.dumps(data),
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == server.fan_plan(data)


@pytest.mark.parametrize(
    "room,current,reason,expected",
    [
        (18, 21, "cold_step", 22),
        (20.5, 20.5, "step_up", 21),
        (23, 21, "confirm_step", 21),
    ],
)
def test_preview_confirmed_increases(endpoint, room, current, reason, expected):
    unit = preview_unit(max_c=22, setpoint_c=current, samples=[[606, room], [8, room]])
    assert preview_request(endpoint, [unit]) == (
        200,
        {"units": [{"reason": reason, "setpoint_c": expected}]},
    )


@pytest.mark.parametrize("step,current", [(0.1, 21.3), (0.5, 21.5), (1, 22)])
def test_preview_preserves_grid_setpoint(endpoint, step, current):
    unit = preview_unit(
        max_c=22, step_c=step, setpoint_c=current, samples=[[591, 21.6], [4, 21.5]]
    )
    assert preview_request(endpoint, [unit])[1]["units"][0]["setpoint_c"] == current


@pytest.mark.parametrize("minimum", [16, 18, 20])
def test_hot_unit_at_minimum_never_switches_off(endpoint, minimum):
    unit = preview_unit(
        max_c=22,
        device_min_c=minimum,
        setpoint_c=minimum,
        samples=[[613, 23], [7, 23.2]],
    )
    assert preview_request(endpoint, [unit]) == (
        200,
        {"units": [{"reason": "hold_far_above", "setpoint_c": minimum}]},
    )
    status, data = control_request(endpoint, [dict(unit, blocked=False)])
    assert status == 200
    assert data["command"] is None


def start_partial_body(sock):
    sock.sendall(
        b"POST /v1/assess HTTP/1.1\r\nHost: local\r\n"
        b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{"
    )


def test_partial_body_does_not_block_control(endpoint):
    with socket.create_connection(endpoint, timeout=3) as slow:
        start_partial_body(slow)
        status, data = control_request(endpoint)
        assert status == 200 and data["command"] is not None


def test_body_deadline_despite_trickle(endpoint, monkeypatch):
    from select import select

    monkeypatch.setattr(server, "TIMEOUT", 0.3)
    with socket.create_connection(endpoint, timeout=3) as slow:
        start_partial_body(slow)
        for delay in [0.04, 0.06, 0.05] * 6:
            if select([slow], [], [], delay)[0]:
                break
            slow.sendall(b" ")
        else:
            pytest.fail("Each byte renewed the body timeout")
        response = http.client.HTTPResponse(slow)
        response.begin()
        assert response.status == 408


@pytest.mark.parametrize(
    "partial", [b"GET /v1/health HTTP/1.1", b"GET /v1/health HTTP/1.1\r\nHost: local"]
)
def test_request_deadline_despite_header_trickle(endpoint, monkeypatch, partial):
    from select import select

    monkeypatch.setattr(server, "TIMEOUT", 0.3)
    with socket.create_connection(endpoint, timeout=3) as slow:
        slow.sendall(partial)
        for delay in [0.04, 0.06, 0.05] * 6:
            if select([slow], [], [], delay)[0]:
                assert slow.recv(1) == b""
                break
            slow.sendall(b" ")
        else:
            pytest.fail("Each byte renewed the request timeout")


def test_hot_off_grid_unit_holds_device_minimum(endpoint):
    unit = preview_unit(
        max_c=22, device_min_c=16.2, setpoint_c=16.3, samples=[[613, 23], [7, 23.2]]
    )
    assert preview_request(endpoint, [unit]) == (
        200,
        {"units": [{"reason": "strong_down", "setpoint_c": 16.2}]},
    )


@pytest.mark.parametrize(
    "start,room,end", [(20, 24.6, 19.5), (24, 19, 24.5), (16, 21, 16.5)]
)
def test_full_range(endpoint, start, room, end):
    unit = preview_unit(
        blocked=False,
        setpoint_c=start,
        samples=[[60, room + 0.1 if start == 16 else room], [0, room]],
    )
    status, result = control_request(endpoint, [unit])
    assert status == 200
    assert result["command"] == {"index": 0, "from_c": start, "to_c": end}


def test_preview_full_device_range(endpoint):
    unit = preview_unit(setpoint_c=28, samples=[[120, 19], [0, 19]])
    status, result = preview_request(endpoint, [unit])
    assert status == 200
    assert 28 < result["units"][0]["setpoint_c"] <= 30
