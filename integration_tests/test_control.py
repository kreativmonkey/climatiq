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

import pytest

from app import control as planner
from app import preview, server

REQUEST_ID = "0123456789abcdef0123456789abcdef"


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
        "request_id": REQUEST_ID,
        "outdoor_c": None,
        "units": [unit()] if units is None else units,
        **changes,
    }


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
        {"setpoint_c": 24},
        {"setpoint_c": 20, "samples": [[180, 25], [60, 25]]},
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
        {"samples": [[600.001, 19.5], [0, 19.4]]},
        {"samples": [[600.0000001, 19.5], [0, 19.4]]},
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
    "bad",
    [
        None,
        [],
        {},
        payload(units=[]),
        payload(units=[unit()] * 257),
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


def test_no_logs_or_extra_response_data(endpoint, capsys):
    assert http(endpoint, json.dumps(payload(request_id=REQUEST_ID.upper())))[1] == {
        "request_id": REQUEST_ID.upper(),
        "command": {"index": 0, "from_c": 22.0, "to_c": 22.5},
    }
    assert http(endpoint, b"private-user-value")[0] == 400
    assert capsys.readouterr() == ("", "")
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
