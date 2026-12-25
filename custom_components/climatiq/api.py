"""Local, versioned ClimatIQ API. No Home Assistant credentials are required."""

import asyncio
import json
import math
import re
from time import monotonic

from aiohttp import ClientError
from yarl import URL

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession


class BackendError(Exception):
    """The endpoint is unreachable or does not speak ClimatIQ v1."""


class _UnsupportedRequest(BackendError):
    """The planner rejected a request before planning (HTTP 400)."""


def suggest_url(hass: HomeAssistant) -> str:
    if "hassio" not in hass.config.components:
        return ""
    from homeassistant.components.hassio import get_addons_info

    try:
        apps = get_addons_info(hass) or {}
    except HomeAssistantError:
        return ""
    candidates = [
        slug for slug in apps if re.fullmatch(r"(?:local|[0-9a-f]{8})_climatiq", slug)
    ]
    if len(candidates) != 1:
        return ""
    host = candidates[0].replace("_", "-")
    return f"http://{host}:8099"


def normalize_url(raw: str) -> str:
    url = URL(raw.strip())
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.port == 0
        or url.user is not None
        or url.password is not None
        or url.path != "/"
        or url.query_string
        or url.fragment
    ):
        raise ValueError("Expected HTTP(S) origin")
    return str(url.origin())


async def _request(hass, url, path, payload=None, *, headers=None):
    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(6):
            async with session.request(
                "GET" if payload is None else "POST",
                f"{url}/v1/{path}",
                json=payload,
                headers=headers,
                allow_redirects=False,
            ) as response:
                if response.status == 400:
                    raise _UnsupportedRequest
                if response.status != 200:
                    raise BackendError
                data = await response.json()
    except (TimeoutError, ClientError, ValueError, RecursionError) as exc:
        raise BackendError from exc
    if not isinstance(data, dict):
        raise BackendError
    return data


async def check_backend(hass, url, *, require_heat_start=False):
    data = await _request(hass, url, "health")
    if data.get("service") != "climatiq" or data.get("api") != 1:
        raise BackendError
    if require_heat_start and data.get("heat_start") is not True:
        raise BackendError
    return data.get("full_range") is True


async def _capabilities(hass, url):
    """Refresh per app so upgrades take effect without an integration reload."""
    key = f"climatiq.full_range.{url}"
    expires, *flags = hass.data.get(key, (0, False, False))
    if monotonic() >= expires:
        try:
            data = await _request(hass, url, "health")
        except BackendError:
            return False, False
        if data.get("service") != "climatiq" or data.get("api") != 1:
            return False, False
        flags = [data.get("full_range") is True, data.get("report_interval") is True]
        hass.data[key] = (monotonic() + 300, *flags)
    return tuple(flags)


async def _supports_full_range(hass, url):
    return (await _capabilities(hass, url))[0]


async def supports_report_interval(hass, url):
    """Older apps reject the learned report interval as an unknown field."""
    return (await _capabilities(hass, url))[1]


def without_cadence(unit):
    """Unit without cadence fields, and without the synthetic age-0 sample
    that only means something together with silence="plausible"."""
    stripped = {
        k: v for k, v in unit.items() if k not in ("report_interval_s", "silence")
    }
    samples = unit.get("samples")
    if unit.get("silence") == "plausible" and samples and samples[-1][0] == 0:
        stripped["samples"] = samples[:-1]
    return stripped


def _without_interval(payload):
    stripped = payload.copy()
    stripped["units"] = [without_cadence(unit) for unit in payload["units"]]
    return stripped


def _legacy_range(payload):
    legacy = _without_interval(payload)
    legacy.pop("full_range", None)
    legacy["units"] = [
        {k: v for k, v in unit.items() if k != "head_c"} for unit in legacy["units"]
    ]
    return legacy


async def control(hass, url, payload, *, mode, readback=None):
    headers = {"X-ClimatIQ-Mode": mode}
    if readback:
        headers["X-ClimatIQ-Readback"] = json.dumps([readback], allow_nan=False)
    if payload.get("full_range") and not await _supports_full_range(hass, url):
        payload = _legacy_range(payload)
    elif any(
        "report_interval_s" in unit for unit in payload["units"]
    ) and not await supports_report_interval(hass, url):
        payload = _without_interval(payload)
    excluded = set()
    try:
        data = await _request(hass, url, "control", payload, headers=headers)
    except _UnsupportedRequest:
        # Older v1 planners reject unknown fields. Preserve fresh peers and
        # unit indices, but exclude the carried rooms from the fallback plan.
        if payload.get("full_range"):
            hass.data.pop(f"climatiq.full_range.{url}", None)
        retry = _legacy_range(payload)
        units = retry["units"]
        strip_economy = False
        if any("economic_step" in unit for unit in units):
            # Probe only after rejection. A missing health response must not
            # prevent the one retry for conventional comfort control.
            try:
                health = await _request(hass, url, "health")
            except BackendError:
                health = {}
            strip_economy = health.get("economic_step") is not True
        for i, unit in enumerate(units):
            if strip_economy:
                unit.pop("economic_step", None)
            if unit.get("last_known"):
                excluded.add(i)
                unit["blocked"] = True
                unit.pop("last_known")
        if not excluded and not strip_economy and not payload.get("full_range"):
            raise
        data = await _request(hass, url, "control", retry, headers=headers)
    if (
        set(data) != {"request_id", "command"}
        or data["request_id"] != payload["request_id"]
    ):
        raise BackendError
    command = data["command"]
    if command is not None and (
        not isinstance(command, dict)
        or (
            set(command) != {"index", "from_c", "to_c"}
            and not (
                set(command) == {"index", "from_c", "to_c", "hvac_mode"}
                and command["hvac_mode"] == "heat"
            )
        )
        or type(command["index"]) is not int
        or not 0 <= command["index"] < len(payload["units"])
        or command["index"] in excluded
        or any(
            type(command[key]) not in (int, float) or not 16 <= command[key] <= 30
            for key in ("from_c", "to_c")
        )
    ):
        raise BackendError
    return command


async def assess(hass, url, payload):
    data = await _request(hass, url, "assess", payload)
    states = data.get("comfort")
    rate = data.get("defrost_per_hour")
    if (
        not isinstance(states, list)
        or len(states) != len(payload["units"])
        or any(state not in ("below", "within", "above", "unknown") for state in states)
        or "defrost_per_hour" not in data
        or (
            rate is not None
            and (type(rate) not in (int, float) or not 0 <= rate < math.inf)
        )
    ):
        raise BackendError
    return states, rate


async def preview(hass, url, payload):
    data = await _request(hass, url, "preview", payload)
    units = data.get("units")
    if not isinstance(units, list) or len(units) != len(payload["units"]):
        raise BackendError
    for result, unit in zip(units, payload["units"], strict=True):
        if (
            not isinstance(result, dict)
            or set(result) != {"reason", "setpoint_c"}
            or not isinstance(result["reason"], str)
        ):
            raise BackendError
        value = result["setpoint_c"]
        if value is not None and (
            type(value) not in (int, float)
            or unit["mode"] != "heat"
            or unit["device_min_c"] is None
            or unit["device_max_c"] is None
            or not max(16, unit["device_min_c"])
            <= value
            <= min(30, unit["device_max_c"])
            or not unit["step_c"]
            or abs(math.remainder(value - unit["device_min_c"], unit["step_c"])) > 1e-7
        ):
            raise BackendError
    return units


async def fan_plan(hass, url, payload):
    """The app can select an offered action, never an entity or a speed."""
    data = await _request(hass, url, "fan", payload)
    if (
        not isinstance(data, dict)
        or set(data) != {"action", "reason"}
        or data["action"] not in ("hold", "assist", "explore")
        or (data["action"] != "hold" and payload[data["action"]] is not True)
        or not isinstance(data["reason"], str)
        or not 1 <= len(data["reason"]) <= 64
    ):
        raise BackendError
    return data["action"]
