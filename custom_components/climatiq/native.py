"""Local device adapter for ClimatIQ's optional heating controller."""

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from datetime import timedelta
import logging
import math
from statistics import linear_regression
from uuid import uuid4

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.const import UnitOfTemperature
from homeassistant.core import callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN, quiet
from .api import BackendError, control
from .economic import economic_step_valid
from .fan_control import FanControl
from .selection import DeviceSelection
from .core.selection import needs_recovery
from .selection_repairs import update_selection_issues
from .quality import LAST_KNOWN_MAX_AGE_S
from .mpc import PredictiveControl
from .trip import settings as trip_settings

_LOGGER = logging.getLogger(__name__)
INTERVAL = timedelta(minutes=15)
HANDOVER = timedelta(minutes=30)
READBACK = timedelta(seconds=90)
LATE_STOP_GRACE = timedelta(minutes=5)
RESTORE_SETTLE = timedelta(seconds=60)


def _climate_id(value):
    return (
        isinstance(value, str)
        and valid_entity_id(value)
        and value.startswith("climate.")
    )


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt_util.parse_datetime(value)
        return parsed if parsed is not None and parsed.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def conflicting_controller(hass, devices) -> str | None:
    """Return a conflicting sensor ID, or None; never acquire device ownership.

    managed_climates maps arbitrary head keys to exact climate entity IDs and
    remains a veto in every state. Legacy managed_heads contains aliases, not
    reliable entity IDs: without a mapping, ownership cannot be ruled out.
    Only freshly reported, non-restored 'wartung' releases that legacy veto;
    'aus' can restore a snapshot and 'schatten' is not a writer-free contract.
    """
    devices = set(devices)
    if not devices:
        return None
    if not all(_climate_id(entity) for entity in devices):
        raise ValueError("Invalid controlled devices")
    now = dt_util.utcnow()
    for state in hass.states.async_all("sensor"):
        attrs = state.attributes
        if "managed_climates" in attrs:
            mapping = attrs["managed_climates"]
            if not isinstance(mapping, Mapping) or any(
                not isinstance(head, str) or not head or not _climate_id(entity)
                for head, entity in mapping.items()
            ):
                return state.entity_id
            if devices.intersection(mapping.values()):
                return state.entity_id
            # A complete, unrelated mapping is more precise than head aliases.
            if mapping or not attrs.get("managed_heads"):
                continue
        if "managed_heads" not in attrs:
            continue
        heads = attrs["managed_heads"]
        if not isinstance(heads, (list, tuple)) or any(
            not isinstance(head, str) or not head for head in heads
        ):
            return state.entity_id
        if not heads:
            continue
        if not (
            state.state == "wartung"
            and not attrs.get("restored")
            and not attrs.get("assumed_state")
            and timedelta(0) <= now - state.last_reported <= timedelta(seconds=300)
        ):
            return state.entity_id
    return None


def _valid_settings(value):
    return (
        isinstance(value, list)
        and len(value) == 3
        and isinstance(value[0], str)
        and value[0] not in ("", "unknown", "unavailable")
        and (value[1] is None or _finite(value[1]))
        and (value[2] is None or isinstance(value[2], str))
    )


def _valid_fan_step(step, settings):
    return (
        isinstance(step, dict)
        and _valid_settings(settings)
        and settings[0] == "heat"
        and _finite(settings[1])
        and isinstance(settings[2], str)
        and step.get("action") in ("assist", "explore", "quieter")
        and isinstance(step.get("before"), str)
        and step["before"] != settings[2]
        and _finite(step.get("room_c"))
        and (step["action"] != "explore" or isinstance(step.get("key"), str))
    )


def _valid_restored(data):
    if (
        not isinstance(data, dict)
        or not {"paused", "observed", "pending", "next_at"} <= data.keys()
    ):
        return False
    if not isinstance(data["paused"], dict) or not isinstance(data["observed"], dict):
        return False
    if any(
        not _climate_id(entity) or _timestamp(until) is None
        for entity, until in data["paused"].items()
    ):
        return False
    if any(
        not _climate_id(entity) or not _valid_settings(settings)
        for entity, settings in data["observed"].items()
    ):
        return False
    if data["next_at"] is not None and _timestamp(data["next_at"]) is None:
        return False
    readback = data.get("readback", {})
    if not isinstance(readback, dict) or any(
        not _climate_id(entity)
        or not isinstance(result, dict)
        or not {"requested_c", "observed_c", "result", "at"} <= result.keys()
        or not _finite(result["requested_c"])
        or (result["observed_c"] is not None and not _finite(result["observed_c"]))
        or result["result"] not in ("confirmed", "timeout", "changed")
        or _timestamp(result["at"]) is None
        or ("stop_expires" in result and _timestamp(result["stop_expires"]) is None)
        or ("priority_after" in result and _timestamp(result["priority_after"]) is None)
        or (
            "awaiting_mode" in result
            and (
                result["awaiting_mode"] is not True
                or result.get("requested_mode") != "off"
                or "stop_expires" not in result
                or result.get("observed_mode") not in (None, "heat")
                or result["result"] != "timeout"
            )
        )
        for entity, result in readback.items()
    ):
        return False
    if (
        "last_selection_stop" in data
        and _timestamp(data["last_selection_stop"]) is None
    ):
        return False
    attention = data.get("selection_attention", {})
    if not isinstance(attention, dict) or any(
        not _climate_id(entity)
        or reason
        not in ("unconfirmed_stop", "unconfirmed_restart", "changed_while_stopped")
        for entity, reason in attention.items()
    ):
        return False
    cycles = data.get("overheat_cycles", {})
    if not isinstance(cycles, dict) or any(
        not _climate_id(entity)
        or not isinstance(cycle, dict)
        or _timestamp(cycle.get("stop")) is None
        or cycle.get("hours") not in (2, 4, 8)
        or ("restart" in cycle and _timestamp(cycle["restart"]) is None)
        for entity, cycle in cycles.items()
    ):
        return False
    stopped = data.get("auto_stopped", {})
    if not isinstance(stopped, dict) or any(
        not _climate_id(entity)
        or _timestamp(at) is None
        or (
            data["observed"].get(entity, [None])[0] != "off"
            and not (
                data["observed"].get(entity, [None])[0] == "heat"
                and readback.get(entity, {}).get("awaiting_mode")
                and attention.get(entity) == "unconfirmed_stop"
            )
        )
        for entity, at in stopped.items()
    ):
        return False
    held = data.get("held", {})
    if not isinstance(held, dict) or any(
        entity not in data["paused"] or value is not True
        for entity, value in held.items()
    ):
        return False
    owned = data.get("fan_owned")
    if owned is not None and (
        not isinstance(owned, dict)
        or not _climate_id(owned.get("entity"))
        or not _finite(owned.get("at"))
        or owned.get("action") == "quieter"
        or not _valid_fan_step(owned, owned.get("settings"))
        or owned["settings"] != data["observed"].get(owned["entity"])
    ):
        return False
    pending = data["pending"]
    if isinstance(pending, dict) and "fan" in pending:
        step = pending["fan"]
        settings = pending.get("settings")
        if isinstance(step, dict) and "quiet" in step:
            if (
                owned
                or type(step["quiet"]) is not bool
                or step.get("action") != ("quiet_on" if step["quiet"] else "quiet_off")
                or not _valid_settings(settings)
                or settings[0] != "heat"
                or settings[:2] != data["observed"].get(pending.get("entity"), [])[:2]
            ):
                return False
        elif step == {"action": "return"}:
            if (
                not owned
                or owned["entity"] != pending.get("entity")
                or settings != [*owned["settings"][:2], owned["before"]]
            ):
                return False
        elif (
            owned
            or not _valid_fan_step(step, settings)
            or data["observed"].get(pending.get("entity"))
            != [*settings[:2], step["before"]]
        ):
            return False
    return pending is None or (
        isinstance(pending, dict)
        and {"entity", "settings", "expires"} <= pending.keys()
        and _climate_id(pending["entity"])
        and _valid_settings(pending["settings"])
        and (
            "stop" not in pending
            or (
                pending["stop"] is True
                and pending["settings"][0] == "off"
                and data["observed"].get(pending["entity"], [None])[0] == "heat"
                and "fan" not in pending
            )
        )
        and _timestamp(pending["expires"]) is not None
    )


def controller_store(hass, entry_id):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.control", private=True, atomic_writes=True
    )


def _verified_device(device):
    """Only live device reports can authorize a step or confirm its target."""
    return (
        device is not None
        and device.state not in ("unknown", "unavailable")
        and not device.attributes.get("restored")
        and not device.attributes.get("assumed_state")
    )


def _settings(device):
    return _reported_settings(device) if _verified_device(device) else None


def _reported_settings(device):
    """Read displayed settings. Only verified devices may authorize control."""
    if device is None or device.state in ("unknown", "unavailable"):
        return None
    attrs = device.attributes
    target = attrs.get("temperature")
    if not _finite(target):
        target = None
    return [device.state, target, attrs.get("fan_mode")]


def _permit_starts(hass, config, profiles):
    """Keep authorizations local and count a shared thermometer only once."""
    selected = config.get("automatic_heat")
    if not isinstance(selected, list) or not selected:
        return
    pairs = list(zip(config["units"], profiles, strict=True))
    heated = {
        unit["temperature"] for unit, profile in pairs if profile["mode"] == "heat"
    }
    for unit, profile in pairs:
        entity = unit["climate"]
        device = hass.states.get(entity)
        modes = device.attributes.get("hvac_modes") if device else None
        if (
            entity in selected
            and profile["mode"] == "off"
            and unit.get("temperature")
            and unit["temperature"] not in heated
            and isinstance(modes, (list, tuple))
            and "heat" in modes
            and "off" in modes
        ):
            profile["allow_heat_start"] = True


def _eligible(profile, device, *, standby=False):
    features = device.attributes.get("supported_features", 0) if device else 0
    return (
        (
            profile["mode"] == "heat"
            or (profile["mode"] == "off" and profile.get("allow_heat_start") is True)
        )
        and _verified_device(device)
        and device.attributes.get("temperature_unit", "°C") == "°C"
        and isinstance(features, int)
        and not isinstance(features, bool)
        and features & ClimateEntityFeature.TARGET_TEMPERATURE
        and profile["step_c"] in (0.5, 1.0)
        and profile["device_min_c"] is not None
        and profile["device_max_c"] is not None
        and profile["setpoint_c"] is not None
        and 16 <= profile["min_c"] < profile["max_c"] <= 28
        and bool(profile["samples"])
        and 0
        <= profile["samples"][-1][0]
        <= (
            LAST_KNOWN_MAX_AGE_S
            if profile.get("last_known") is True or standby
            else 300
        )
    )


def _last_known_demand(profile, direction):
    """Check the real observation only. Silence is never a trend sample."""
    if (
        profile.get("last_known") is not True
        or profile["mode"] != "heat"
        or not profile["samples"]
        or direction not in (-1, 1)
        or any(
            k in profile for k in ("allow_heat_start", "economic_step", "rollback_c")
        )
    ):
        return False
    age, room = profile["samples"][-1]
    return (
        300 < age <= LAST_KNOWN_MAX_AGE_S
        and 5 <= room <= 35
        and (room < profile["min_c"] if direction == 1 else room > profile["max_c"])
    )


def _extended_evidence(profile, direction, *, owned=False):
    """Recheck a continuous, non-recovering deviation at the HA boundary."""
    if profile.get("last_known") is True:
        return _last_known_demand(profile, direction)
    samples = profile["samples"]
    if len(samples) < 2 or not 0 <= samples[-1][0] <= 300:
        return False
    latest, value = samples[-1]
    if not owned and direction * (value - samples[-2][1]) > 0:
        return False
    bound = profile["min_c"] if direction > 0 else profile["max_c"]
    previous = None
    covered = False
    times, values = [], []
    for age, temp in reversed(samples):
        if age - latest > 600:
            break
        if previous is not None and age <= previous:
            return False
        if not covered:
            if previous is not None and age - previous > 300:
                return False
            if direction * (temp - bound) >= 0:
                return False
            covered = age - latest >= 300
        if age <= 600:
            times.append(-age)
            values.append(temp)
        previous = age
    if not covered or len(times) < 2 or times[0] - times[-1] < 60:
        return False
    slope = linear_regression(times, values).slope
    if owned:
        return needs_recovery(value, bound, slope * 3600)
    return direction * slope <= 0


def _safe_step(profile, command, *, predictive_start=False, owned=False):
    before, after = command["from_c"], command["to_c"]
    low, high, step = (
        profile["device_min_c"],
        profile["device_max_c"],
        profile["step_c"],
    )
    samples = profile["samples"]
    if "hvac_mode" in command:
        if (
            profile["blocked"]
            or "last_known" in profile
            or profile.get("allow_heat_start") is not True
            or profile["mode"] != "off"
            or command["hvac_mode"] != "heat"
            or step not in (0.5, 1)
            or low is None
            or high is None
            or before != profile["setpoint_c"]
            or not 16 <= profile["min_c"] < profile["max_c"] <= 28
            or not max(16, low) <= before <= min(30, high)
            or (before - low) % step
        ):
            return False
        midpoint = (profile["min_c"] + profile["max_c"]) / 2
        return (
            max(16, low, midpoint) <= after <= min(30, high, profile["max_c"])
            and (after - low) % step == 0
            and after - step < midpoint
            and (predictive_start or _extended_evidence(profile, 1, owned=owned))
        )
    if (
        profile["blocked"]
        or before != profile["setpoint_c"]
        or profile["mode"] != "heat"
        or step not in (0.5, 1)
        or not max(16, low) <= before <= min(30, high)
        or not max(16, low) <= after <= min(30, high)
        or abs(after - before) != step
        or (after - low) % step
        or not samples
    ):
        return False
    direction = 1 if after > before else -1
    cap = profile["max_c"] if direction > 0 else profile["min_c"]
    excess = direction * (after - cap)
    if excess > 0:
        margin = profile.get("setpoint_margin_c", 0)
        return (
            type(margin) in (float, int)
            and 0 < margin <= 3
            and margin % 0.5 == 0
            and excess <= margin
            and _extended_evidence(profile, direction)
        )
    if profile.get("last_known") is True:
        return _last_known_demand(profile, direction)
    if len(samples) < 2 or not 0 <= samples[-1][0] <= 300:
        return False
    latest_age, latest = samples[-1]
    for age, value in reversed(samples):
        if age > 600:
            return False
        if after > before:
            if value >= profile["min_c"] or latest > samples[-2][1]:
                return False
        elif value <= profile["max_c"] or latest < samples[-2][1]:
            return False
        if age - latest_age >= 60:
            return True
    return False


def input_snapshot(hass, units):
    """Include report times so even a same-value refresh invalidates a decision."""
    return tuple(
        (state, state.last_reported) if (state := hass.states.get(entity)) else None
        for unit in units
        for entity in (
            unit["climate"],
            unit["temperature"],
            unit.get("quiet_control", {}).get("entity"),
        )
        if entity
    )


def fresh_temperature(hass, unit):
    sensor = hass.states.get(unit["temperature"]) if unit.get("temperature") else None
    try:
        valid = sensor is not None and _finite(float(sensor.state))
    except (TypeError, ValueError, OverflowError):
        valid = False
    return bool(
        valid
        and not sensor.attributes.get("restored")
        and not sensor.attributes.get("assumed_state")
        and sensor.attributes.get("unit_of_measurement") == "°C"
        and 0 <= (dt_util.utcnow() - sensor.last_reported).total_seconds() <= 300
    )


def _current_report(hass, unit, profile):
    """Revalidate the selected observation against HA, including after I/O."""
    if profile.get("last_known") is not True:
        return fresh_temperature(hass, unit)
    source = hass.states.get(unit["temperature"]) if unit.get("temperature") else None
    if not source or not profile["samples"]:
        return False
    try:
        value = float(source.state)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        source.attributes.get("unit_of_measurement") == "°C"
        and not source.attributes.get("restored")
        and not source.attributes.get("assumed_state")
        and 5 <= value <= 35
        and round(value, 3) == profile["samples"][-1][1]
        and 300
        < (dt_util.utcnow() - source.last_reported).total_seconds()
        <= LAST_KNOWN_MAX_AGE_S
    )


class SetpointGuard:
    """Track stable observed settings locally. No history survives a reload."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.windows = {}
        self.supported = None
        self.sources = {}
        for unit in entry.data["units"]:
            if not (unit.get("setpoint_margin_c") or unit.get("setpoint_reduction_c")):
                continue
            for key in ("climate", "temperature"):
                if unit.get(key):
                    self.sources.setdefault(unit[key], set()).add(unit["climate"])
        if self.sources:
            entry.async_on_unload(
                async_track_state_change_event(hass, list(self.sources), self._changed)
            )

    @callback
    def _changed(self, event):
        entity = event.data["entity_id"]
        old, new = event.data["old_state"], event.data["new_state"]
        # Also catch a change and reversal between coordinator polls.
        if entity.startswith("climate."):
            if _settings(old) == _settings(new):
                return
        elif new and new.attributes.get("unit_of_measurement") == "°C":
            try:
                if math.isfinite(float(new.state)):
                    return
            except (TypeError, ValueError):
                pass
        for climate in self.sources[entity]:
            self.windows.pop(climate, None)

    def apply(self, unit, profile, now, allowed):
        """Only extend the wire profile when this particular step is justified."""
        entity = unit["climate"]
        margin = unit.get("setpoint_margin_c", 0)
        if type(margin) not in (int, float) or not 0 < margin <= 3 or margin % 0.5:
            self.windows.pop(entity, None)
            return "disabled"
        if self.supported is not True:
            return "unsupported_backend"
        device = self.hass.states.get(entity)
        if not (
            allowed
            and _current_report(self.hass, unit, profile)
            and _eligible(profile, device)
        ):
            self.windows.pop(entity, None)
            return "blocked"
        settings = _settings(device)
        window = self.windows.get(entity)
        if (
            window is None
            or settings != window[0]
            or not timedelta(0) <= now - window[2] <= timedelta(seconds=300)
        ):
            self.windows[entity] = (settings, now, now)
            return "stabilizing"
        self.windows[entity] = (settings, window[1], now)
        if now - window[1] < INTERVAL:
            return "stabilizing"
        room = profile["samples"][-1][1]
        if profile["min_c"] <= room <= profile["max_c"]:
            return "within_band"
        direction = 1 if room < profile["min_c"] else -1
        cap = profile["max_c"] if direction > 0 else profile["min_c"]
        candidate = profile["setpoint_c"] + direction * profile["step_c"]
        if direction * (candidate - cap) <= 0:
            return "normal_step"
        if direction * (candidate - cap) > margin or not max(
            16, profile["device_min_c"]
        ) <= candidate <= min(30, profile["device_max_c"]):
            return "limit_reached"
        if not _extended_evidence(profile, direction):
            return "waiting_for_evidence"
        profile["setpoint_margin_c"] = margin
        return "ready"


async def shadow_assessment(hass, config, profiles, outdoor, snapshot):
    """Ask the real planner what it would do, without a store or service relay."""
    units = []
    results = []
    _permit_starts(hass, config, profiles)
    conflict = any(profile["mode"] == "other" for profile in profiles)
    for unit, profile in zip(config["units"], profiles, strict=True):
        device = hass.states.get(unit["climate"])
        blocked = (
            conflict
            or hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS
            or not _current_report(hass, unit, profile)
            or not _eligible(profile, device)
        )
        samples = profile["samples"]
        ready = bool(
            samples
            and (
                profile.get("last_known")
                or any(samples[-1][0] + 60 <= age <= 600 for age, _ in samples)
            )
        )
        units.append({**profile, "blocked": blocked or not ready})
        results.append(
            {
                "shadow_control": True,
                "shadow_state": "blocked"
                if blocked
                else "hold"
                if ready
                else "waiting",
                "shadow_observed_c": profile["setpoint_c"],
                "shadow_setpoint_c": None,
                "shadow_step_c": None,
                "control_step_c": profile["step_c"],
            }
        )
    try:
        command = await control(
            hass,
            config["url"],
            {"units": units, "outdoor_c": outdoor, "request_id": uuid4().hex},
            mode="shadow",
        )
        if snapshot != input_snapshot(hass, config["units"]):
            raise BackendError
        if command is not None:
            index = command["index"]
            if not _safe_step(units[index], command) or not _current_report(
                hass, config["units"][index], units[index]
            ):
                raise BackendError
            if command.get("hvac_mode") == "heat":
                results[index]["shadow_hvac_mode"] = "heat"
            results[index].update(
                shadow_state="proposed",
                shadow_setpoint_c=command["to_c"],
                shadow_step_c=command["to_c"] - command["from_c"],
            )
    except BackendError:
        for result in results:
            result["shadow_state"] = "unavailable"
    return results


class NativeControl:
    """Only HA owns entity IDs, manual overrides, persistence and service calls."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.units = entry.data["units"]
        self.devices = [unit["climate"] for unit in self.units]
        self.quiet_switches = {
            u["quiet_control"]["entity"]: u["climate"]
            for u in self.units
            if u.get("quiet_control", {}).get("kind") == "switch"
        }
        self.store = controller_store(hass, entry.entry_id)
        self.lock = asyncio.Lock()
        self.running = False
        self.online = False
        self.allowed = set()
        self.suspect = set()
        self.holding = set()
        self.last_known = set()
        self.manual_since = {}
        self.restoring = {}
        # A new controller instance has no continuous proof of ownership.
        self.selection = DeviceSelection(self)
        self.fan = FanControl(self)
        self.mpc = (
            PredictiveControl(self) if entry.data.get("mpc_control") is True else None
        )
        self.economics = []
        self.economic_status = {}
        self.advance = None
        self.advance_pending = None
        self.boosts = {}
        self._issued_temperature = None
        self.failed_since = {}
        self.heat_requests = {}
        self.revision = 0
        self.prepared = None
        self.readback_event = None
        self.persistence_ok = False

    async def load(self):
        self.persistence_ok = False
        self.online = False
        try:
            stored = await self.store.async_load()
        except Exception as exc:
            raise HomeAssistantError("Could not load controller state") from exc
        self.data = (
            {
                "paused": {},
                "observed": {},
                "pending": None,
                "next_at": None,
            }
            if stored is None
            else deepcopy(stored)
        )
        if not _valid_restored(self.data):
            raise HomeAssistantError("Invalid controller state")

        pending = self.data["pending"]
        if pending and (
            pending.get("stop")
            or pending["entity"] in self.data.get("auto_stopped", {})
        ):
            # Keep the original deadline. A reload cannot verify the handoff,
            # but an observed off state still needs a path back to heat.
            self.data.setdefault("selection_attention", {})[pending["entity"]] = (
                "unconfirmed_stop" if pending.get("stop") else "unconfirmed_restart"
            )
        if pending and pending["entity"] not in self.devices:
            self.data["pending"] = None
        owned = self.data.get("fan_owned")
        if owned and owned["entity"] not in self.devices:
            self.fan.observe(owned["entity"], None, None, False, dt_util.utcnow())
            await self._save()
        now = dt_util.utcnow()
        # Climate integrations can publish partial state during startup. Only
        # defer comparison after a missing target, never a complete change or
        # a pending command. Existing handovers and holds stay in the store.
        self.restoring = {}
        for entity in self.devices:
            old = self.data["observed"].get(entity)
            current = _settings(self.hass.states.get(entity))
            if (
                entity not in self.data.get("auto_stopped", {})
                and old
                and old[1] is not None
                and (not pending or pending["entity"] != entity)
                and (current is None or current[1] is None)
            ):
                self.restoring[entity] = None
        changes = [
            self._observe(entity, self.hass.states.get(entity), now)
            for entity in self.devices
        ]
        if any(changes) or pending:
            await self._save()
        self.persistence_ok = True

    async def stop(self):
        self.running = False
        self.revision += 1
        async with self.lock:
            self.online = False

    def start(self):
        self.running = True
        self.entry.async_on_unload(
            async_track_state_change_event(
                self.hass, [*self.devices, *self.quiet_switches], self._changed
            )
        )

    def snapshot(self):
        gate = self.entry.data.get("control_enable")
        enabled = self.hass.states.get(gate) if isinstance(gate, str) else None
        return (
            self.revision,
            input_snapshot(self.hass, self.units),
            enabled.last_changed if enabled else None,
            trip_settings(self.hass, self.entry.entry_id),
            # Ignore repeat reports but replan on a changed ventilation reading
            # or a sensor outage during an awaited device operation.
            tuple(
                (state.last_changed, state.attributes.get("unit_of_measurement"))
                if (state := self.hass.states.get(source))
                else None
                for cfg, prefix in [
                    (self.entry.data, ""),
                    *((u, "local_") for u in self.units),
                ]
                for role in (
                    "ventilation_flow",
                    "supply_temperature",
                    "extract_temperature",
                )
                if (source := cfg.get(prefix + role))
            ),
        )

    @callback
    def _changed(self, event):
        if not self.running:
            return
        source = event.data["entity_id"]
        entity = self.quiet_switches.get(source, source)
        old, new = event.data["old_state"], event.data["new_state"]
        if (
            source == entity
            and _settings(old) == _settings(new)
            and (
                not self.units[self.devices.index(entity)].get("quiet_control")
                or (
                    old
                    and new
                    and old.attributes.get("preset_mode")
                    == new.attributes.get("preset_mode")
                )
            )
        ):
            return
        device = new if entity == source else self.hass.states.get(entity)
        self.revision += 1
        if _settings(device) is None:
            self.boosts.pop(entity, None)
        self.entry.async_create_task(
            self.hass,
            self._observe_event(entity, device, new if source != entity else None),
            "ClimatIQ device readback",
        )

    async def _observe_event(self, entity, device, switch=None):
        async with self.lock:
            if not self.running:
                return
            changed = self._observe(entity, device, dt_util.utcnow(), switch)
            if changed:
                await self._save()
            # Verification can change without altering persisted settings.
            for sensor in self.hass.data[DOMAIN]:
                if sensor.coordinator.config_entry is self.entry and (
                    changed or sensor.climate == entity
                ):
                    sensor.async_write_ha_state()

    def _observe(self, entity, device, now, switch=None):
        settings = _settings(device)
        old = self.data["observed"].get(entity)
        pending = self.data["pending"]
        expected = pending and pending["entity"] == entity
        if entity in self.restoring:
            if settings is None:
                return False
            if settings != old and not expected:
                if self.restoring[entity] is None:
                    self.restoring[entity] = now + RESTORE_SETTLE
                if now < self.restoring[entity]:
                    return False
            # A matching report needs no transition. A sustained difference
            # falls through to the normal manual-change and off-hold logic.
            self.restoring.pop(entity)
        if expected and _timestamp(pending["expires"]) is None:
            self.persistence_ok = self.online = False
            raise HomeAssistantError("Invalid pending readback state")
        expired = expected and now >= _timestamp(pending["expires"])
        # Only a matching readback during this live session conveys authority
        # to undo an in-band step. Any other change ends that authority.
        if self.advance and self.advance[0] == entity and settings != self.advance[1]:
            self.advance = None
        if self.advance_pending and self.advance_pending[0] == entity:
            if (
                expected
                and not expired
                and settings == pending["settings"]
                and settings == self.advance_pending[1]
            ):
                self.advance = self.advance_pending
                self.advance_pending = None
            elif expired or not expected or settings is None or settings != old:
                self.advance_pending = None
        stopping = expected and pending.get("stop")
        restarting = expected and entity in self.data.get("auto_stopped", {})
        if not expired and (
            settings is None
            or (
                (
                    stopping
                    or (
                        old
                        and old[0] == "off"
                        and entity in self.data.get("auto_stopped", {})
                    )
                )
                and settings[0] == "off"
                and settings[1] is None
                and (not stopping or settings[2] in (None, pending["settings"][2]))
            )
        ):
            self.boosts.pop(entity, None)
            return False
        unit = self.units[self.devices.index(entity)]
        active = quiet.read(self.hass, unit, device, switch)
        previous = self.data.get("quiet_observed", {}).get(entity, {})
        changed_quiet = False
        if active is not None:
            changed_quiet = (
                previous.get("control") == unit["quiet_control"]
                and previous.get("state") is not active
            )
            self.data.setdefault("quiet_observed", {})[entity] = {
                "control": unit["quiet_control"],
                "state": active,
            }
        fan_command = expected and "fan" in pending
        quiet_command = fan_command and "quiet" in pending["fan"]
        # A separate quiet control can change the physical fan before or
        # after its own echo. Never extend the original command deadline.
        if (
            unit.get("quiet_control", {}).get("kind") in ("switch", "preset")
            and settings
            and old
            and settings[:2] == old[:2]
            and settings[2] != old[2]
        ):
            echo = self.data.get("fan_readback", {}).get(entity, {})
            until = _timestamp(echo.get("fan_until"))
            follows = (
                not expected
                and not changed_quiet
                and until
                and now < until
                and active is echo.get("requested")
                and active is not None
            )
            if (quiet_command and not expired) or follows:
                if entity in self.boosts and self.boosts[entity][1] == old:
                    self.boosts[entity] = (self.boosts[entity][0], settings.copy())
                self.data["observed"][entity] = settings
                self.fan.stable[entity] = (settings, now)
                if follows:
                    return True
                pending["settings"][2] = settings[2]
                if not changed_quiet and active is not pending["fan"]["quiet"]:
                    return True
        acknowledged = (
            expected
            and (
                active is pending["fan"]["quiet"]
                and (
                    "preset_mode" not in pending["fan"]
                    or (
                        device
                        and device.attributes.get("preset_mode")
                        == pending["fan"]["preset_mode"]
                    )
                )
                if quiet_command
                else not changed_quiet
            )
            and not expired
            and (
                settings == pending["settings"]
                or (
                    stopping
                    and settings
                    and settings[:2] == pending["settings"][:2]
                    and settings[2] is None
                )
            )
        )
        if (
            expired
            or acknowledged
            or changed_quiet
            or (settings is not None and settings != old)
        ):
            self.fan.observe(
                entity, settings, pending if expected else None, acknowledged, now
            )
        if (
            expected
            and not fan_command
            and (
                expired
                or changed_quiet
                or settings != old
                or settings == pending["settings"]
            )
        ):
            confirmed = acknowledged
            self.data.setdefault("readback", {})[entity] = {
                "requested_c": pending["settings"][1],
                "observed_c": settings[1] if settings else None,
                "result": "confirmed"
                if confirmed
                else "timeout"
                if expired
                else "changed",
                "at": now.isoformat(),
            }
            if stopping:
                self.data["readback"][entity].update(
                    requested_mode="off",
                    stop_expires=pending["expires"],
                    observed_mode=settings[0] if settings else None,
                    reason=pending.get("reason"),
                )
            if confirmed and "room_report_at" in pending:
                self.data["readback"][entity]["room_report_at"] = pending[
                    "room_report_at"
                ]
            if not confirmed:
                _LOGGER.warning(
                    "Heating step unconfirmed for %s (requested %s, observed %s)",
                    entity,
                    pending["settings"][1],
                    settings[1] if settings else None,
                )
            record = self.data["readback"][entity]
            self.readback_event = (
                None
                if stopping
                else {
                    "unit": self.devices.index(entity) + 1,
                    "action": "prepare_heat"
                    if pending["settings"][0] == "off"
                    else "start_heat"
                    if old and old[0] == "off"
                    else "setpoint",
                    **{k: record[k] for k in ("result", "requested_c", "observed_c")},
                }
            )
        if (
            (stopping or restarting)
            and not acknowledged
            and (expired or (settings and settings != old))
        ):
            self.data.setdefault("selection_attention", {})[entity] = (
                "unconfirmed_stop" if stopping else "unconfirmed_restart"
            )
            if restarting:
                # Yield the next slot to a peer. Measure from dispatch so
                # polling jitter cannot cost the cold room a second slot.
                record["priority_after"] = (
                    _timestamp(pending["expires"]) - READBACK + 2 * INTERVAL
                ).isoformat()
            if (
                settings is None
                or (
                    settings[0] == "off"
                    and (
                        not stopping
                        or now <= _timestamp(pending["expires"]) + LATE_STOP_GRACE
                    )
                )
                or (stopping and settings == old)
            ):
                # Incomplete off feedback is not a manual handover. Retain the
                # stop and require fresh demand before retrying a restart.
                if stopping and (settings is None or settings == old):
                    record["awaiting_mode"] = True
                    self.data.setdefault("auto_stopped", {})[entity] = now.isoformat()
                elif settings:
                    self.data["observed"][entity] = settings
                    if stopping:
                        self.selection.stopped(entity, now, pending.get("reason"))
                self.data["pending"] = None
                self.boosts.pop(entity, None)
                self.prepared = None
                return True
            if stopping and settings[0] == "heat":
                # A handover during readback still counts as a failed stop.
                self.selection.record_stop_attempt(entity, now, pending.get("reason"))
        if not expected and settings:
            readback = self.data.get("readback", {}).get(entity, {})
            if readback.get("awaiting_mode"):
                # A late off has a shorter grace period than the control slot.
                # A later manual off must still reach the handover below.
                deadline = _timestamp(readback["stop_expires"])
                if settings == old and now < deadline + INTERVAL - READBACK:
                    return False
                del readback["awaiting_mode"]
                if settings[0] == "off" and now <= deadline + LATE_STOP_GRACE:
                    self.selection.stopped(entity, now, readback.get("reason"))
                    self.data["observed"][entity] = settings
                    return True
                self.data.get("auto_stopped", {}).pop(entity, None)
                if settings[0] == "heat":
                    self.selection.record_stop_attempt(
                        entity, now, readback.get("reason")
                    )
                if settings == old:
                    return True
            if (
                entity in self.data.get("auto_stopped", {})
                and settings[0] == "off"
                and settings != old
                and (
                    old[1] is None
                    or old[1] == settings[1]
                    or (
                        "stop_expires" in readback
                        and now < _timestamp(readback["stop_expires"])
                    )
                    or (
                        self.data.get("selection_attention", {}).get(entity)
                        == "unconfirmed_restart"
                        and settings[1] == readback.get("requested_c")
                        and old[1] != settings[1]
                    )
                )
            ):
                # Off fan reports never establish a handover. A late target
                # may complete a partial report or our own preparation.
                self.data["observed"][entity] = settings
                return True
        if acknowledged:
            # Only unwind acknowledged increases made in this session. A
            # user's already elevated starting target is the immutable floor.
            if fan_command:
                # Carry a confirmed temperature floor across our own fan change.
                if entity in self.boosts and self.boosts[entity][1] == old:
                    self.boosts[entity] = (self.boosts[entity][0], settings.copy())
            elif (
                self.running
                and pending is self._issued_temperature
                and old
                and settings[0] == old[0] == "heat"
                and _finite(old[1])
                and _finite(settings[1])
                and old[2] == settings[2]
            ):
                floor = self.boosts.get(entity, (old[1], None))[0]
                if settings[1] > floor:
                    self.boosts[entity] = (floor, settings.copy())
                else:
                    self.boosts.pop(entity, None)
            else:
                self.boosts.pop(entity, None)
            # Some integrations ignore hvac_mode on set_temperature. Only
            # prepare a second call after the setpoint is echoed while off.
            if stopping:
                self.selection.stopped(entity, now, pending.get("reason"))
            elif settings[0] == "heat":
                cycle = self.data.get("overheat_cycles", {}).get(entity)
                if restarting and cycle and "restart" not in cycle:
                    cycle["restart"] = now.isoformat()
                self.data.get("selection_attention", {}).pop(entity, None)
                self.data.get("auto_stopped", {}).pop(entity, None)
            elif settings[0] == "off" and self.running:
                self.prepared = (entity, settings, now + READBACK)
            self.data["pending"] = None
        elif expired or changed_quiet or (old is not None and settings != old):
            self.data.get("fan_readback", {}).get(entity, {}).pop("fan_until", None)
            if (
                entity in self.data.get("auto_stopped", {})
                and settings
                and settings[0] == "off"
            ):
                # A changed target can be a handover. Never infer
                # permission to restart from it, but surface the lost recovery.
                self.data.setdefault("selection_attention", {})[entity] = (
                    "changed_while_stopped"
                )
            elif (
                not (stopping or restarting)
                and settings
                and settings[0] == "heat"
                and settings[1] is not None
            ):
                self.data.get("selection_attention", {}).pop(entity, None)
            self.cancel_heat(entity)
            self.data.get("auto_stopped", {}).pop(entity, None)
            self.manual_since[entity] = now
            self.boosts.pop(entity, None)
            self.prepared = None
            self.data["paused"][entity] = (now + HANDOVER).isoformat()
            if entity in self.entry.data.get("automatic_heat", []):
                if (settings and settings[0] == "off") or (
                    expected and old and old[0] == "off" and not restarting
                ):
                    # The timestamp identifies this pause for compare-and-resume.
                    # Manual off or an unconfirmed start never expires on a timer.
                    self.data.setdefault("held", {})[entity] = True
                elif settings and settings[0] == "heat":
                    self.data.get("held", {}).pop(entity, None)
            if expected:
                self.data["pending"] = None
        elif old == settings:
            return (
                active is not None and previous.get("control") != unit["quiet_control"]
            )
        if settings is not None:
            self.data["observed"][entity] = settings
            if unit.get("quiet_control"):
                self.fan.stable[entity] = (settings, now)
        return True

    async def _save(self):
        self.persistence_ok = False
        try:
            if not _valid_restored(self.data):
                raise HomeAssistantError("Invalid controller state")
            await self.store.async_save(deepcopy(self.data))
            if await self.store.async_load() != self.data:
                raise HomeAssistantError("Could not verify controller state")
        except Exception:
            self.online = False
            raise
        self.persistence_ok = True
        if "auto_stopped" in self.data or "selection_attention" in self.data:
            update_selection_issues(self.hass, self.entry, self.data)

    def _paused(self, entity):
        until = self.data["paused"].get(entity)
        if until is not None and _timestamp(until) is None:
            self.persistence_ok = self.online = False
            raise HomeAssistantError("Invalid manual pause state")
        return (
            until
            if until
            and (
                self.data.get("held", {}).get(entity)
                or _timestamp(until) > dt_util.utcnow()
            )
            else None
        )

    def unverified_device(self, entity):
        state = self.hass.states.get(entity)
        return bool(
            state
            and (
                state.attributes.get("assumed_state")
                or state.attributes.get("restored")
            )
        )

    def status(self, entity):
        if not self.running or not self.online or not self._compatible():
            return "disconnected", None
        until = self._paused(entity)
        if until:
            return "paused", until
        if self.unverified_device(entity):
            return "blocked", None
        state = self.hass.states.get(entity)
        if (
            entity in self.holding
            and entity not in self.restoring
            and not self.data["pending"]
        ):
            if (
                state
                and (
                    state.state == "heat"
                    or (
                        state.state == "off"
                        and entity in self.entry.data.get("automatic_heat", [])
                    )
                )
                and all(
                    (s := self.hass.states.get(e)) and s.state in ("off", "heat")
                    for e in self.devices
                )
            ):
                return "holding", None
        if entity not in self.allowed or self.data["pending"]:
            return "blocked", None
        return "active", None

    def cancel_heat(self, entity, record_id=None):
        request = self.heat_requests.get(entity)
        if request and (record_id is None or request[0] == record_id):
            del self.heat_requests[entity]
            self.revision += 1

    def heat_requested(self, entity):
        request = self.heat_requests.get(entity)
        return bool(request and dt_util.utcnow() < request[1])

    def request_heat(self, entity, record_id, upper_c):
        """One explicit, session-only request. Never replay feedback from disk."""
        index = self.devices.index(entity)
        if self.status(entity)[0] != "active" or not self._fresh(index):
            return
        room = self.hass.states.get(self.units[index]["temperature"])
        if not 5 <= float(room.state) < upper_c:
            return
        self.heat_requests[entity] = (
            record_id,
            dt_util.utcnow() + INTERVAL + 2 * READBACK,
        )
        self.revision += 1

    def _requested_step(self, units):
        """A person's direct request replaces the need to infer cold from a trend.

        Select only from the same authorized, unblocked profiles as the planner.
        Never borrow the extended device margin or use a carried reading.
        """
        for entity in tuple(self.heat_requests):
            i = self.devices.index(entity)
            unit = units[i]
            if not self.heat_requested(entity) or self._paused(entity):
                self.heat_requests.pop(entity, None)
                continue
            if unit["blocked"] or unit.get("last_known") or not self._fresh(i):
                continue
            source = self.hass.states.get(self.units[i]["temperature"])
            room = float(source.state)
            if (
                source.attributes.get("restored")
                or source.attributes.get("assumed_state")
                or not 5 <= room < unit["max_c"]
                or not unit["samples"]
                or round(room, 3) != unit["samples"][-1][1]
            ):
                continue
            low, high, current, step = (
                unit[key]
                for key in ("device_min_c", "device_max_c", "setpoint_c", "step_c")
            )
            if not max(16, low) <= current <= min(30, high) or (current - low) % step:
                continue
            command = {"index": i, "from_c": current}
            if unit["mode"] == "off" and unit.get("allow_heat_start"):
                midpoint = (unit["min_c"] + unit["max_c"]) / 2
                target = low + math.ceil((midpoint - low) / step) * step
                if target <= room:
                    target = low + (math.floor((room - low) / step) + 1) * step
                command["hvac_mode"] = "heat"
            elif unit["mode"] == "heat":
                target = current + step
            else:
                continue
            if max(16, low) <= target <= min(30, high, unit["max_c"]):
                return {**command, "to_c": target}
        return None

    async def resume(self, entity, until):
        async with self.lock:
            if (
                not self._compatible()
                or self.status(entity) != ("paused", until)
                or entity not in self.data["observed"]
                or self.data["observed"].get(entity)
                != _reported_settings(self.hass.states.get(entity))
            ):
                raise ServiceValidationError(
                    "Manual pause changed or device unavailable"
                )
            held = self.data.get("held", {}).pop(entity, None)
            attention = self.data.get("selection_attention", {}).pop(entity, None)
            del self.data["paused"][entity]
            self.revision += 1
            try:
                await self._save()
            except Exception:
                if attention:
                    self.data["selection_attention"][entity] = attention
                if held:
                    self.data["held"][entity] = True
                self.data["paused"][entity] = until
                raise

    def _compatible(self):
        # A retired coupling may still own these devices. Only an explicitly
        # confirmed reconfiguration removes this saved veto.
        if (
            not self.persistence_ok
            or self.entry.data.get("controller_status")
            or self.hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS
        ):
            return False
        if len(set(self.devices)) != len(self.devices) or any(
            not unit.get("temperature") for unit in self.units
        ):
            return False
        enable = self.entry.data.get("control_enable")
        if enable is not None and (
            not isinstance(enable, str)
            or not enable.startswith(("input_boolean.", "binary_sensor."))
            or not self.hass.states.is_state(enable, "on")
        ):
            return False
        return conflicting_controller(self.hass, self.devices) is None

    def _fresh(self, index):
        return self.devices[index] not in self.suspect and fresh_temperature(
            self.hass, self.units[index]
        )

    def _unused_report(self, index):
        """One correction per original reading across heads sharing a sensor.

        Confirmed and failed requests both leave durable readbacks. Compare
        against the report time, including a previous step while still fresh.
        """
        sensor = self.units[index]["temperature"]
        source = self.hass.states.get(sensor)
        if not source:
            return False
        for unit in self.units:
            if unit.get("temperature") != sensor:
                continue
            manual = self.manual_since.get(unit["climate"])
            if manual and manual >= source.last_reported:
                return False
            for field in ("readback", "fan_readback"):
                record = self.data.get(field, {}).get(unit["climate"])
                if record is not None:
                    at = _timestamp(record.get("at"))
                    # Older records, failures and fan actions retain the
                    # conservative acknowledgement boundary.
                    if field == "readback" and record.get("result") == "confirmed":
                        used = _timestamp(record.get("room_report_at"))
                        if used and at and used <= at:
                            at = used
                    if at is None or at >= source.last_reported:
                        return False
        return True

    def _can_use(self, index, profile):
        if profile.get("last_known") is not True:
            return self._fresh(index)
        entity = self.devices[index]
        return (
            entity in self.last_known
            and entity not in self.suspect
            and _current_report(self.hass, self.units[index], profile)
        )

    def _rollback(self, index, profile, now):
        entity = self.devices[index]
        device = self.hass.states.get(entity)
        owned = self.boosts.get(entity)
        if self._fresh(index):
            self.failed_since.pop(entity, None)
            return None
        failed = self.failed_since.setdefault(entity, now)
        # Allow a missing report to recover. Never start, switch modes,
        # override a handoff, or use an unconfirmed target as a baseline.
        if (
            not owned
            or entity in self.holding
            or entity in self.last_known
            or now - failed < timedelta(minutes=5)
            or self._paused(entity)
            or not device
            or _settings(device) != owned[1]
            or device.state != "heat"
            or profile["mode"] != "heat"
            or profile["setpoint_c"] != owned[1][1]
            or device.attributes.get("temperature_unit", "°C") != "°C"
            or not isinstance(device.attributes.get("supported_features"), int)
            or not device.attributes["supported_features"]
            & ClimateEntityFeature.TARGET_TEMPERATURE
        ):
            return None
        lo, hi, step = (
            profile["device_min_c"],
            profile["device_max_c"],
            profile["step_c"],
        )
        current = profile["setpoint_c"]
        unit = self.units[index]
        if (
            step not in (0.5, 1)
            or not _finite(lo)
            or not _finite(hi)
            or not 16 <= unit["min_c"] < unit["max_c"] <= 28
            or not unit["max_c"]
            < current
            <= unit["max_c"] + min(3, unit.get("setpoint_margin_c", 0))
            or not max(16, lo, unit["min_c"], owned[0])
            <= current - step
            < current
            <= min(30, hi)
            or (current - lo) % step
        ):
            return None
        return current - step

    def _economic_offer(self, units, now):
        """Bound one verified advance to one plant and one interval."""
        if self.entry.data.get("economic_control") is not True:
            return
        if self.advance:
            entity, settings, until = self.advance
            self.economic_status[entity] = "preheating"
            index = self.devices.index(entity)
            if now < until or _settings(self.hass.states.get(entity)) != settings:
                return
            action = "return"
        else:
            if len(self.economics) != len(units):
                return
            candidates = [
                i for i, d in enumerate(self.economics) if d["action"] == "advance"
            ]
            if len(candidates) != 1:
                return
            index = candidates[0]
            entity = self.devices[index]
            self.economic_status[entity] = "guarded"
            last = self.data.get("economic_next")
            if last is not None and (
                _timestamp(last) is None or now < _timestamp(last)
            ):
                return
            if any(
                other["mode"] != "off" for i, other in enumerate(units) if i != index
            ):
                return
            if any(
                other.get("allow_heat_start")
                and other["samples"]
                and other["samples"][-1][1] < other["min_c"]
                for other in units
            ):
                return
            action = "advance"
        unit = units[index]
        if (
            "last_known" in unit
            or "rollback_c" in unit
            or not economic_step_valid(unit, action)
        ):
            return
        unit.pop("setpoint_margin_c", None)
        unit["economic_step"] = action
        self.economic_status[entity] = "offered_" + action

    async def cycle(self, profiles, outdoor, snapshot):
        self.economic_status = {}
        self.fan.diagnostics = {}
        if not self.running or not self._compatible() or snapshot != self.snapshot():
            self.fan.stable.clear()
            self.online = False
            return
        async with self.lock:
            if (
                not self.running
                or not self._compatible()
                or snapshot != self.snapshot()
            ):
                self.online = False
                return
            now = dt_util.utcnow()
            changes = [
                self._observe(entity, self.hass.states.get(entity), now)
                for entity in self.devices
            ]
            if self.fan.finish_quiet_assists(profiles, now) or any(changes):
                await self._save()
            _permit_starts(self.hass, self.entry.data, profiles)
            if self.selection.observe(profiles, outdoor, now):
                await self._save()
            readbacks = self.data.get("readback", {})
            self.allowed = {
                entity
                for i, entity in enumerate(self.devices)
                if entity not in self.restoring
                and not readbacks.get(entity, {}).get("awaiting_mode")
                and (
                    self._can_use(i, profiles[i])
                    or (entity in self.last_known and profiles[i]["mode"] == "off")
                )
                and _eligible(
                    profiles[i],
                    self.hass.states.get(entity),
                    standby=entity in self.last_known and profiles[i]["mode"] == "off",
                )
            }
            if any(profile["mode"] == "other" for profile in profiles):
                self.allowed.clear()
            next_at = self.data["next_at"]
            if next_at is not None and _timestamp(next_at) is None:
                self.persistence_ok = self.online = False
                raise HomeAssistantError("Invalid controller wait state")
            waiting = self.data["pending"] is not None or (
                next_at is not None and now < _timestamp(next_at)
            )
            # A preparation is short-lived, bound to this exact device state,
            # and never restored after unload. The planner must select it again.
            continuation = None
            if self.prepared and self.data["pending"] is None:
                prepared, settings, expires = self.prepared
                if now < expires and settings == _settings(
                    self.hass.states.get(prepared)
                ):
                    continuation = prepared
                else:
                    self.prepared = None
            units = [
                {
                    **profile,
                    "blocked": bool(
                        (waiting and entity != continuation)
                        or entity not in self.allowed
                        or (
                            entity in self.last_known
                            and (
                                not profile.get("last_known")
                                or not self._unused_report(i)
                            )
                        )
                        or self._paused(entity)
                    ),
                }
                for i, (entity, profile) in enumerate(
                    zip(self.devices, profiles, strict=True)
                )
            ]
            rollbacks = {}
            for index, (entity, profile) in enumerate(
                zip(self.devices, profiles, strict=True)
            ):
                target = self._rollback(index, profile, now)
                if (
                    target is not None
                    and not waiting
                    and not continuation
                    and all(item["mode"] in ("off", "heat") for item in profiles)
                ):
                    rollbacks[index] = target
                    units[index] = {
                        **profile,
                        "blocked": False,
                        "samples": [],
                        "rollback_c": target,
                    }
                    for field in ("setpoint_margin_c", "allow_heat_start"):
                        units[index].pop(field, None)
            requested = None if rollbacks else self._requested_step(units)
            if not requested and not rollbacks and not waiting and not continuation:
                self._economic_offer(units, now)
            for unit in units:
                unit.pop("mpc_raise_margin_c", None)
            try:
                command = await control(
                    self.hass,
                    self.entry.data["url"],
                    {"units": units, "outdoor_c": outdoor, "request_id": uuid4().hex},
                    mode="native",
                    readback=self.readback_event,
                )
                self.readback_event = None
            except BackendError:
                self.online = False
                return
            if (
                not self.running
                or not self._compatible()
                or snapshot != self.snapshot()
            ):
                self.online = False
                return
            self.online = True
            if command is not None:
                index = command["index"]
                rollback = index in rollbacks
                action = units[index].get("economic_step")
                economic = bool(action and not _safe_step(units[index], command))
                if economic and (
                    "hvac_mode" in command
                    or command["from_c"] != profiles[index]["setpoint_c"]
                    or command["to_c"] - command["from_c"]
                    != (0.5 if action == "advance" else -0.5)
                    or not economic_step_valid(units[index], action)
                    or (
                        action == "return"
                        and (not self.advance or self.advance[0] != self.devices[index])
                    )
                ):
                    self.online = False
                    _LOGGER.warning("Rejected invalid economic heating step")
                    return
                if (
                    rollback
                    and (
                        "hvac_mode" in command
                        or command["from_c"] != profiles[index]["setpoint_c"]
                        or command["to_c"] != rollbacks[index]
                        or self._rollback(index, profiles[index], dt_util.utcnow())
                        != rollbacks[index]
                    )
                ) or (
                    not rollback
                    and not economic
                    and not _safe_step(
                        units[index],
                        command,
                        owned=self.devices[index] in self.data.get("auto_stopped", {}),
                    )
                ):
                    self.online = False
                    _LOGGER.warning(
                        "Rejected a heating command outside the configured profile"
                    )
                    return
            # A normal comfort correction or rollback has priority. Only a
            # successful idle plan permits the local, explicit one-shot action.
            if command is None and requested is not None:
                command = requested
                index = command["index"]
                rollback = economic = False
            device_offer = None
            cold_owned = {
                i
                for i, unit in enumerate(units)
                if self.devices[i] in self.data.get("auto_stopped", {})
                and unit["samples"]
                and unit["samples"][-1][1] < unit["min_c"]
                and not (
                    (after := readbacks.get(self.devices[i], {}).get("priority_after"))
                    and now < _timestamp(after)
                )
            }
            if (
                (command is None or (cold_owned and "hvac_mode" not in command))
                and not rollbacks
                and not self.heat_requests
                and (not waiting or continuation)
                and not self.data.get("fan_owned")
                and not self.advance
                and not self.advance_pending
                and not any(u.get("economic_step") for u in units)
            ):
                device_offer = self.selection.choose(units, dt_util.utcnow())
                # Only a cold, owned restart outranks a normal correction.
                if (
                    command
                    and device_offer
                    and (
                        device_offer["index"] not in cold_owned
                        or device_offer.get("hvac_mode") != "heat"
                    )
                ):
                    device_offer = None
                if device_offer:
                    index = device_offer["index"]
                    entity = self.devices[index]
                    if (
                        units[index]["blocked"]
                        or entity not in self.entry.data.get("automatic_selection", [])
                        or entity not in self.entry.data.get("automatic_heat", [])
                        or device_offer["from_c"] != units[index]["setpoint_c"]
                        or device_offer.get("hvac_mode") not in ("heat", "off")
                        or (
                            device_offer["hvac_mode"] == "heat"
                            and (
                                entity not in self.data.get("auto_stopped", {})
                                or units[index]["mode"] != "off"
                                or not _safe_step(
                                    units[index], device_offer, predictive_start=True
                                )
                            )
                        )
                        or (continuation and continuation != entity)
                    ):
                        self.selection.diagnostics[entity] = "blocked"
                        device_offer = None
                        if command:
                            index = command["index"]
                    else:
                        command = device_offer
                        rollback = economic = False
            selection = None
            if self.mpc:
                priority = bool(
                    rollbacks
                    or requested
                    or continuation
                    or self.data["pending"]
                    or self.data.get("fan_owned")
                    or self.advance
                    or self.advance_pending
                    or (command and ("hvac_mode" in command or economic))
                )
                mpc_units = [
                    {**unit, "mpc_raise_margin_c": profile.get("mpc_raise_margin_c")}
                    for unit, profile in zip(units, profiles, strict=True)
                ]
                selection = await self.mpc.decide(mpc_units, command, priority)
                if (
                    snapshot != self.snapshot()
                    or not self.running
                    or not self._compatible()
                    or dt_util.utcnow() - now > timedelta(seconds=10)
                ):
                    self.mpc.diagnostics["status"] = "stale"
                    self.mpc.forecast = {}
                    return
            if selection is not None and device_offer is None:
                index, change, label = selection
                self.fan.diagnostics = (
                    {
                        device: {
                            "reason": "mpc",
                            "readback": self.data.get("fan_readback", {}).get(device),
                        }
                        for device in self.devices
                    }
                    if self.entry.data.get("fan_control")
                    else {}
                )
                if index is None:
                    if command:
                        return
                    if self.entry.data.get(
                        "fan_exploration"
                    ) is True and await self.fan.cycle(
                        profiles, now, snapshot, None, waiting, False, explore_only=True
                    ):
                        self.mpc.diagnostics.update(
                            status="fallback", reason="fan_trial"
                        )
                        self.mpc.forecast = {}
                    return
                entity = self.devices[index]
                if waiting or self._paused(entity) or not self._fresh(index):
                    return
                if "quiet" in change:
                    await self.fan.issue_quiet(
                        index,
                        change["quiet"],
                        profiles[index],
                        self.mpc.reference_frame["units"][index]["target_c"],
                        now,
                        snapshot,
                    )
                    return
                if label is not None:
                    before = self.data["observed"][entity][2]
                    step = {
                        "action": "assist"
                        if self.fan._next(entity, before) == label
                        else "quieter",
                        "before": before,
                        "room_c": profiles[index]["samples"][-1][1],
                    }
                    if step["action"] == "assist":
                        step["mpc_target_c"] = self.mpc.reference_frame["units"][index][
                            "target_c"
                        ]
                    await self.fan._issue(entity, label, step, now, snapshot)
                    return
                command = {
                    "index": index,
                    "from_c": profiles[index]["setpoint_c"],
                    "to_c": change["setpoint_c"],
                }
                rollback = economic = False
            elif not device_offer and await self.fan.cycle(
                profiles,
                now,
                snapshot,
                command,
                waiting,
                bool(
                    rollbacks
                    or requested
                    or continuation
                    or any(u.get("economic_step") for u in units)
                    or (
                        self.mpc
                        and self.mpc.diagnostics.get("reason") == "emergency_correction"
                    )
                ),
            ):
                return
            if (
                snapshot != self.snapshot()
                or not self.running
                or not self._compatible()
            ):
                return
            if command is None:
                return
            entity = self.devices[index]
            if self._paused(entity) or self.data["pending"] is not None:
                return
            settings = self.data["observed"][entity].copy()
            starting = command.get("hvac_mode") == "heat"
            switch = starting and settings[1] == command["to_c"]
            if continuation is not None and (
                not switch or entity != continuation or dt_util.utcnow() >= expires
            ):
                if command is requested and entity == continuation:
                    self.cancel_heat(entity)
                return
            self.prepared = None
            stopping = command is device_offer and command.get("hvac_mode") == "off"
            if stopping:
                if (
                    settings[0] != "heat"
                    or settings[1] != command["from_c"]
                    or command["to_c"] != settings[1]
                ):
                    return
                settings[0] = "off"
            elif switch:
                settings[0] = "heat"
            settings[1] = command["to_c"]
            issued = dt_util.utcnow()
            self.data["pending"] = {
                "entity": entity,
                "settings": settings,
                "expires": (issued + READBACK).isoformat(),
            }
            if stopping:
                self.data["pending"]["stop"] = True
                self.data["pending"]["reason"] = self.selection.diagnostics.get(entity)
            # The input snapshot is checked again after saving the intent.
            # A report arriving later while awaiting the device is still unused.
            source = self.hass.states.get(self.units[index]["temperature"])
            if not rollback and source is not None:
                self.data["pending"]["room_report_at"] = (
                    source.last_reported.isoformat()
                )
            self.data["next_at"] = (issued + INTERVAL).isoformat()
            if economic and action == "advance":
                self.data["economic_next"] = (issued + timedelta(hours=1)).isoformat()
            await self._save()
            if (
                not self.running
                or (not rollback and not self._can_use(index, profiles[index]))
                or (
                    profiles[index].get("last_known") and not self._unused_report(index)
                )
                or (
                    rollback
                    and self._rollback(index, profiles[index], dt_util.utcnow())
                    != rollbacks[index]
                )
                or snapshot != self.snapshot()
                or not self._compatible()
                or self._paused(entity)
                or dt_util.utcnow() - now > timedelta(seconds=10)
                or (
                    device_offer
                    and (
                        self.heat_requests
                        or entity not in self.entry.data.get("automatic_selection", [])
                        or entity not in self.entry.data.get("automatic_heat", [])
                        or self.selection.choose(units, dt_util.utcnow())
                        != device_offer
                    )
                )
                or (command is requested and not self.heat_requested(entity))
            ):
                self.online = False
                self.data["pending"] = None
                self.data["next_at"] = next_at
                await self._save()
                return
            if starting and not switch and entity in self.heat_requests:
                # The request may finish this handshake, never prepare again
                # after the 15-minute lockout. No extension survives a reload.
                record_id, deadline = self.heat_requests[entity]
                self.heat_requests[entity] = (
                    record_id,
                    min(deadline, issued + 2 * READBACK),
                )
            elif switch or command["to_c"] > command["from_c"]:
                self.cancel_heat(entity)
            # A restored command can match a manual setting after reload.
            self._issued_temperature = self.data["pending"]
            if economic:
                self.economic_status[entity] = "requested_" + action
                if action == "advance":
                    self.advance_pending = (entity, settings.copy(), issued + INTERVAL)
            try:
                await self.hass.services.async_call(
                    "climate",
                    "set_hvac_mode" if switch or stopping else "set_temperature",
                    {"entity_id": entity, "hvac_mode": settings[0]}
                    if switch or stopping
                    else {"entity_id": entity, "temperature": command["to_c"]},
                    blocking=True,
                )
            except HomeAssistantError:
                _LOGGER.warning("Heating command failed, awaiting device readback")
