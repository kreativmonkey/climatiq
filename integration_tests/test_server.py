import http.client
import json
import socket
import threading
import copy
import subprocess
import sys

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
        {"service": "climatiq", "api": 1, "setpoint_margin": True},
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
@pytest.mark.parametrize("path", ["/v1/assess", "/v1/preview"])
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
@pytest.mark.parametrize("path", ["/v1/assess", "/v1/preview"])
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
def test_raw_framing(endpoint, headers, body, status):
    with socket.create_connection(endpoint, timeout=3) as sock:
        sock.sendall(
            b"POST /v1/assess HTTP/1.1\r\nHost: local\r\n"
            + headers.encode()
            + b"\r\n"
            + body
        )
        sock.shutdown(socket.SHUT_WR)
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == status
        assert json.loads(response.read()) == {"error": "request_rejected"}


def test_routes_and_silence(endpoint, capsys):
    assert request(endpoint, method="GET", path="/secret-user-value")[0] == 404
    assert request(endpoint, method="DELETE")[0] == 501
    assert request(endpoint, b"secret-user-value")[0] == 400
    assert capsys.readouterr() == ("", "")


def test_body_timeout(endpoint, monkeypatch):
    monkeypatch.setattr(server, "TIMEOUT", 0.1)
    with socket.create_connection(endpoint, timeout=3) as sock:
        sock.sendall(
            b"POST /v1/assess HTTP/1.1\r\nHost: local\r\n"
            b"Content-Type: application/json\r\nContent-Length: 20\r\n\r\n{"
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
    expected = (200, {"units": [{"reason": "confirm_step", "setpoint_c": 22.0}]})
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
    from datetime import timedelta
    from app.preview import NOW, preview
    from ac_optimizer.appdaemon_app.room_regulator import (
        RegulatorConfig,
        RoomInput,
        RoomState,
        RoomTarget,
        regulate,
    )

    for mode in ("heat", "off"):
        for samples in ([[0, 19]], [[600, 21], [0, 23]], [[1801, 21]], []):
            for current in (None, 16, 22, 30):
                unit = preview_unit(mode=mode, samples=samples, setpoint_c=current)
                decision, _ = regulate(
                    RegulatorConfig(),
                    RoomTarget(22, 20, "heat", "fixed:1"),
                    RoomInput(
                        NOW,
                        tuple(
                            (NOW - timedelta(seconds=age), temp)
                            for age, temp in samples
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
                    ),
                    RoomState(),
                )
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
    from scripts.package_ha import DIST

    with ZipFile(DIST / "climatiq-app.zip") as bundle:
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
        "units": [{"reason": "confirm_step", "setpoint_c": 22.0}]
    }
