"""Stateless internal ClimatIQ HTTP API; Python 3.13+, no HA access."""

import json
import math
import re
import signal
from http.server import BaseHTTPRequestHandler, HTTPServer

if __package__:
    from .defrost import DefrostConfig, defrost_rate_per_run_h
    from .control import control
    from .preview import preview
else:
    from defrost import DefrostConfig, defrost_rate_per_run_h
    from control import control
    from preview import preview

MAX_BODY = 65536
MAX_UNITS = 256
TIMEOUT = 5
DEFROST = DefrostConfig()


def number(value, nullable=False):
    if value is None and nullable:
        return value
    if type(value) not in (int, float):
        raise ValueError
    value = float(value)
    if not math.isfinite(value):
        raise ValueError
    return value


def keys(value, expected):
    if type(value) is not dict or set(value) != set(expected):
        raise ValueError


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def assess(data):
    keys(data, ("outdoor_c", "humidity_pct", "units"))
    outdoor = number(data["outdoor_c"], True)
    humidity = number(data["humidity_pct"], True)
    if humidity is not None and not 0 <= humidity <= 100:
        raise ValueError
    units = data["units"]
    if type(units) is not list or not 1 <= len(units) <= MAX_UNITS:
        raise ValueError
    comfort = []
    for unit in units:
        keys(unit, ("room_c", "min_c", "max_c"))
        room = number(unit["room_c"], True)
        low, high = number(unit["min_c"]), number(unit["max_c"])
        if low >= high:
            raise ValueError
        comfort.append(
            "unknown"
            if room is None
            else "below"
            if room < low
            else "above"
            if room > high
            else "within"
        )
    rate = (
        None if outdoor is None else defrost_rate_per_run_h(outdoor, humidity, DEFROST)
    )
    return {"comfort": comfort, "defrost_per_hour": rate}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        self.request.settimeout(TIMEOUT)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, payload):
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.reply(code, {"error": "request_rejected"})

    def do_GET(self):
        if self.path != "/v1/health":
            self.send_error(404)
        elif self.headers.get_all("Transfer-Encoding") or self.headers.get_all(
            "Content-Length"
        ):
            self.send_error(400)
        else:
            self.reply(200, {"service": "climatiq", "api": 1, "setpoint_margin": True})

    def do_POST(self):
        if self.path not in ("/v1/assess", "/v1/preview", "/v1/control"):
            self.send_error(404)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1:
            self.send_error(400)
            return
        if not lengths:
            self.send_error(411)
            return
        if not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            self.send_error(400)
            return
        size = int(lengths[0])
        if size > MAX_BODY:
            self.send_error(413)
            return
        if (
            len(self.headers.get_all("Content-Type", [])) != 1
            or self.headers.get_content_type() != "application/json"
            or self.headers.get_all("Content-Encoding")
        ):
            self.send_error(415)
            return
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            data = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=unique_object,
                parse_constant=lambda _: number(None),
            )
            result = {
                "/v1/assess": assess,
                "/v1/preview": preview,
                "/v1/control": control,
            }[self.path](data)
        except TimeoutError:
            self.send_error(408)
            return
        except (ValueError, TypeError, OverflowError, RecursionError):
            self.send_error(400)
            return
        self.reply(200, result)


class Server(HTTPServer):
    def handle_error(self, request, client_address):
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with Server(("0.0.0.0", 8099), Handler) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
