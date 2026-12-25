"""Stateless internal ClimatIQ HTTP API; Python 3.13+, no HA access."""

import io
import json
import math
import re
import signal
import sys
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from time import monotonic

if __package__:
    from . import cadence
    from .defrost import DefrostConfig, defrost_rate_per_run_h
    from .control import control
    from .economy import economy
    from .fan import plan as fan_plan
    from .preview import preview
else:
    import cadence
    from defrost import DefrostConfig, defrost_rate_per_run_h
    from control import control
    from economy import economy
    from fan import plan as fan_plan
    from preview import preview

MAX_BODY = 65536
MAX_UNITS = 256
TIMEOUT = 5
DEFROST = DefrostConfig()
LOG_LOCK = Lock()


def log_line(event, **fields):
    """Only callers' fixed labels and sanitized scalars; never HTTP raw data."""
    try:
        stamp = (
            datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
        with LOG_LOCK:
            print(
                stamp,
                event,
                *(f"{key}={value}" for key, value in fields.items()),
                file=sys.stderr,
                flush=True,
            )
    except Exception:
        pass  # A broken log sink must never change an HTTP result.


def measurement(value):
    return format(number(value), ".6g") if value is not None else "unknown"


def control_status(unit, index, command, conflict):
    if conflict:
        return "conflict"
    if command and command["index"] == index:
        return (
            "heat_start_proposed" if command.get("hvac_mode") == "heat" else "proposed"
        )
    if unit["blocked"]:
        return "blocked"
    if unit["mode"] != "heat":
        return "not_heating"
    if unit.get("last_known"):
        return "hold"  # An attested old report is not fresh trend evidence.
    every = [age for age, _ in unit["samples"]]
    interval = cadence.interval(unit.get("report_interval_s"), every)
    window = cadence.window_s(interval) + cadence.bridge(
        sorted(every, reverse=True), unit.get("silence")
    )
    ages = sorted(age for age in every if age <= window)
    if (
        len(ages) < 2
        or ages[0] > cadence.fresh_s(interval)
        or not any(age - ages[0] >= 60 for age in ages[1:])
    ):
        return "insufficient_data"
    return "hold"  # No selected command; do not claim a specific planner cause.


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


class RequestReader(io.RawIOBase):
    """Bound all socket reads, including those inside buffered readline()."""

    def __init__(self, sock):
        self.sock = sock
        self.deadline = monotonic() + TIMEOUT

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)
        return self.sock.recv_into(buffer)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(RequestReader(self.request))

    def log_message(self, *args):
        pass

    def reply(self, status, payload):
        self.request.settimeout(TIMEOUT)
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
        log_line("request_rejected", http=code)
        self.reply(code, {"error": "request_rejected"})

    def cycle_log(self, data, result):
        """Best-effort operational summary, outside the API validation contract."""
        try:
            if self.path == "/v1/fan":
                log_line("fan", action=result["action"], reason=result["reason"])
                return
            units = data["units"]
            if self.path == "/v1/assess":
                states = result["comfort"]
                event, mode, command = "assess", "assess", None
            elif self.path == "/v1/economy":
                choices = result["decisions"]
                log_line(
                    "economy",
                    slots=len(data["slots"]),
                    **Counter(c["action"] for c in choices),
                )
                for i, decision in enumerate(choices):
                    if decision["action"] != "hold":
                        log_line(
                            "comparison",
                            unit=i + 1,
                            action=decision["action"],
                            reason=decision["reason"],
                            due_min=decision["due_minutes"],
                            saving_eur=measurement(decision["saving_eur"]),
                        )
                return
            elif self.path == "/v1/control":
                values = self.headers.get_all("X-ClimatIQ-Mode", [])
                mode = (
                    values[0]
                    if len(values) == 1 and values[0] in ("shadow", "native")
                    else "plan"
                )
                event, command = "control", result["command"]
                conflict = any(unit["mode"] not in ("heat", "off") for unit in units)
                states = [
                    control_status(unit, index, command, conflict)
                    for index, unit in enumerate(units)
                ]
            else:
                return  # Preview and successful health polls remain quiet.
            counts = Counter(states)
            log_line(
                event,
                mode=mode,
                outdoor_c=measurement(data["outdoor_c"]),
                units=len(units),
                **counts,
            )
            if event == "assess":
                return
            for index, (unit, state) in enumerate(zip(units, states, strict=True)):
                samples = unit.get("samples", [])
                latest = min(samples, key=lambda pair: pair[0]) if samples else None
                fields = {
                    "mode": mode,
                    "unit": index + 1,
                    "room_c": measurement(latest[1] if latest else None),
                    "min_c": measurement(unit["min_c"]),
                    "max_c": measurement(unit["max_c"]),
                    "setpoint_c": measurement(unit.get("setpoint_c")),
                    "status": state,
                }
                if unit.get("economic_step") in ("advance", "return"):
                    fields["economic_step"] = unit["economic_step"]
                if unit.get("last_known"):
                    fields["last_known"] = "true"
                fields["hvac"] = unit["mode"]
                fields["sample_age_s"] = (
                    measurement(round(latest[0], 1)) if latest else "unknown"
                )
                if unit.get("last_known") and latest:
                    # Preserve the actual old report age, including near the
                    # freshness boundary; never present it as fresh evidence.
                    fields["sample_age_s"] = latest[0]
                if command and command["index"] == index:
                    fields.update(
                        from_c=measurement(command.get("from_c")),
                        to_c=measurement(command.get("to_c")),
                    )
                log_line("unit", **fields)
            self.readback_log(mode, len(units))
        except Exception:
            log_line("cycle_log_unavailable")

    def readback_log(self, mode, unit_count):
        values = self.headers.get_all("X-ClimatIQ-Readback", [])
        if not values:
            return
        try:
            if len(values) != 1 or len(values[0]) > 8192:
                raise ValueError
            items = json.loads(
                values[0],
                object_pairs_hook=unique_object,
                parse_constant=lambda _: number(None),
            )
            if type(items) is not list or len(items) > unit_count:
                raise ValueError
            seen = set()
            checked = []
            for item in items:
                keys(
                    item,
                    ("unit", "result", "requested_c", "observed_c")
                    + (("action",) if "action" in item else ()),
                )
                unit = item["unit"]
                action = item.get("action", "setpoint")
                if (
                    type(unit) is not int
                    or not 1 <= unit <= unit_count
                    or unit in seen
                    or item["result"] not in ("confirmed", "changed", "timeout")
                    or action not in ("setpoint", "prepare_heat", "start_heat")
                ):
                    raise ValueError
                seen.add(unit)
                checked.append(
                    (
                        unit,
                        action,
                        item["result"],
                        number(item["requested_c"]),
                        number(item["observed_c"], True),
                    )
                )
            for unit, action, outcome, requested, observed in checked:
                log_line(
                    "readback_reported",
                    mode=mode,
                    unit=unit,
                    result=outcome,
                    action=action,
                    requested_c=measurement(requested),
                    observed_c=measurement(observed),
                )
        except Exception:
            log_line("readback_ignored", reason="invalid_header")

    def do_GET(self):
        if self.path != "/v1/health":
            self.send_error(404)
        elif self.headers.get_all("Transfer-Encoding") or self.headers.get_all(
            "Content-Length"
        ):
            self.send_error(400)
        else:
            self.reply(
                200,
                {
                    "service": "climatiq",
                    "api": 1,
                    "heat_start": True,
                    "economic_step": True,
                    "full_range": True,
                    "report_interval": True,
                },
            )

    def do_POST(self):
        if self.path not in (
            "/v1/assess",
            "/v1/preview",
            "/v1/control",
            "/v1/economy",
            "/v1/fan",
        ):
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
                "/v1/economy": economy,
                "/v1/fan": fan_plan,
            }[self.path](data)
        except TimeoutError:
            self.send_error(408)
            return
        except (ValueError, TypeError, OverflowError, RecursionError):
            self.send_error(400)
            return
        self.cycle_log(data, result)
        self.reply(200, result)


class Server(ThreadingHTTPServer):
    def server_activate(self):
        super().server_activate()
        log_line("startup", api=1)

    def handle_error(self, request, client_address):
        log_line("request_failed")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with Server(("0.0.0.0", 8099), Handler) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
