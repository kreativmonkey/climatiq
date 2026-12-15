"""Local device adapter for ClimatIQ's optional heating controller."""

import asyncio
from collections.abc import Mapping
from datetime import timedelta
import logging
import math
from statistics import linear_regression
from uuid import uuid4

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.const import UnitOfTemperature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .api import BackendError, control

_LOGGER = logging.getLogger(__name__)
INTERVAL = timedelta(minutes=15)
HANDOVER = timedelta(minutes=30)
READBACK = timedelta(seconds=90)


def controller_store(hass, entry_id):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.control", private=True, atomic_writes=True
    )


def _settings(device):
    if not device or device.state in ("unknown", "unavailable"):
        return None
    attrs = device.attributes
    target = attrs.get("temperature")
    if type(target) not in (int, float) or not math.isfinite(target):
        target = None
    return [device.state, target, attrs.get("fan_mode")]


def _eligible(profile, device):
    features = device.attributes.get("supported_features", 0) if device else 0
    return (
        profile["mode"] == "heat"
        and device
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
        and profile["samples"][-1][0] <= 300
    )


def _extended_evidence(profile, direction):
    """Recheck a continuous, non-recovering deviation at the HA boundary."""
    samples = profile["samples"]
    if len(samples) < 2 or not 0 <= samples[-1][0] <= 300:
        return False
    latest, value = samples[-1]
    if direction * (value - samples[-2][1]) > 0:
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
    return (
        covered
        and len(times) >= 2
        and times[0] - times[-1] >= 60
        and direction * linear_regression(times, values).slope <= 0
    )


def _safe_step(profile, command):
    before, after = command["from_c"], command["to_c"]
    low, high, step = (
        profile["device_min_c"],
        profile["device_max_c"],
        profile["step_c"],
    )
    samples = profile["samples"]
    if (
        profile["blocked"]
        or before != profile["setpoint_c"]
        or profile["mode"] != "heat"
        or step not in (0.5, 1)
        or not max(16, low) <= before <= min(30, high)
        or not max(16, low) <= after <= min(30, high)
        or abs(after - before) != step
        or (after - low) % step
        or len(samples) < 2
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
        for entity in (unit["climate"], unit["temperature"])
        if entity
    )


def fresh_temperature(hass, unit):
    sensor = hass.states.get(unit["temperature"]) if unit.get("temperature") else None
    return bool(
        sensor
        and sensor.attributes.get("unit_of_measurement") == "°C"
        and 0 <= (dt_util.utcnow() - sensor.last_reported).total_seconds() <= 300
    )


class SetpointGuard:
    """Track stable observed settings locally. No history survives a reload."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.windows = {}
        self.supported = None
        self.sources = {}
        for unit in entry.data["units"]:
            if not unit.get("setpoint_margin_c"):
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
            and fresh_temperature(self.hass, unit)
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
    conflict = any(profile["mode"] == "other" for profile in profiles)
    for unit, profile in zip(config["units"], profiles, strict=True):
        device = hass.states.get(unit["climate"])
        blocked = (
            conflict
            or hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS
            or not fresh_temperature(hass, unit)
            or not _eligible(profile, device)
        )
        samples = profile["samples"]
        ready = bool(
            samples and any(samples[-1][0] + 60 <= age <= 600 for age, _ in samples)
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
        )
        if snapshot != input_snapshot(hass, config["units"]):
            raise BackendError
        if command is not None:
            index = command["index"]
            if not _safe_step(units[index], command) or not fresh_temperature(
                hass, config["units"][index]
            ):
                raise BackendError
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
        self.store = controller_store(hass, entry.entry_id)
        self.lock = asyncio.Lock()
        self.running = False
        self.online = False
        self.allowed = set()
        self.revision = 0

    async def load(self):
        self.data = await self.store.async_load() or {
            "paused": {},
            "observed": {},
            "pending": None,
            "next_at": None,
        }

        pending = self.data["pending"]
        if pending and pending["entity"] not in self.devices:
            self.data["pending"] = None
        now = dt_util.utcnow()
        changes = [
            self._observe(entity, self.hass.states.get(entity), now)
            for entity in self.devices
        ]
        if any(changes) or pending:
            await self._save()

    async def stop(self):
        self.running = False
        self.revision += 1
        async with self.lock:
            self.online = False

    def start(self):
        self.running = True
        self.entry.async_on_unload(
            async_track_state_change_event(self.hass, self.devices, self._changed)
        )

    def snapshot(self):
        return self.revision, input_snapshot(self.hass, self.units)

    @callback
    def _changed(self, event):
        if not self.running or _settings(event.data["old_state"]) == _settings(
            event.data["new_state"]
        ):
            return
        self.revision += 1
        self.entry.async_create_task(
            self.hass,
            self._observe_event(event.data["entity_id"], event.data["new_state"]),
            "ClimatIQ device readback",
        )

    async def _observe_event(self, entity, device):
        async with self.lock:
            if not self.running:
                return
            if self._observe(entity, device, dt_util.utcnow()):
                await self._save()
                for sensor in self.hass.data[DOMAIN]:
                    if sensor.coordinator.config_entry is self.entry:
                        sensor.async_write_ha_state()

    def _observe(self, entity, device, now):
        settings = _settings(device)
        old = self.data["observed"].get(entity)
        pending = self.data["pending"]
        expected = pending and pending["entity"] == entity
        expired = expected and now >= dt_util.parse_datetime(pending["expires"])
        if settings is None and not expired:
            return False
        if expected and (expired or settings != old or settings == pending["settings"]):
            confirmed = not expired and settings == pending["settings"]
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
            if not confirmed:
                _LOGGER.warning(
                    "Heating step unconfirmed for %s (requested %s, observed %s). Pausing control",
                    entity,
                    pending["settings"][1],
                    settings[1] if settings else None,
                )
        if expected and not expired and settings == pending["settings"]:
            self.data["pending"] = None
        elif expired or (old is not None and settings != old):
            self.data["paused"][entity] = (now + HANDOVER).isoformat()
            if expected:
                self.data["pending"] = None
        elif old == settings:
            return False
        if settings is not None:
            self.data["observed"][entity] = settings
        return True

    async def _save(self):
        await self.store.async_save(self.data)
        if await self.store.async_load() != self.data:
            self.online = False
            raise HomeAssistantError("Could not verify controller state")

    def _paused(self, entity):
        until = self.data["paused"].get(entity)
        return (
            until
            if until and dt_util.parse_datetime(until) > dt_util.utcnow()
            else None
        )

    def status(self, entity):
        if not self.running or not self.online:
            return "disconnected", None
        if entity not in self.allowed or self.data["pending"]:
            return "blocked", None
        until = self._paused(entity)
        return ("paused", until) if until else ("active", None)

    async def resume(self, entity, until):
        async with self.lock:
            if (
                not self._compatible()
                or self.status(entity) != ("paused", until)
                or self.data["observed"].get(entity)
                != _settings(self.hass.states.get(entity))
            ):
                raise ServiceValidationError(
                    "Manual pause changed or device unavailable"
                )
            del self.data["paused"][entity]
            self.revision += 1
            try:
                await self._save()
            except Exception:
                self.data["paused"][entity] = until
                raise

    def _compatible(self):
        # A retired coupling may still own these devices. Only an explicitly
        # confirmed reconfiguration removes this saved veto.
        if (
            self.entry.data.get("controller_status")
            or self.hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS
        ):
            return False
        if len(set(self.devices)) != len(self.devices) or any(
            not unit.get("temperature") for unit in self.units
        ):
            return False
        for state in self.hass.states.async_all("sensor"):
            mapping = state.attributes.get("managed_climates")
            if isinstance(mapping, Mapping) and any(
                entity in mapping.values() for entity in self.devices
            ):
                return False
            heads = state.attributes.get("managed_heads")
            if (
                state.state == "versuch"
                and isinstance(heads, (list, tuple))
                and any(entity.split(".", 1)[1] in heads for entity in self.devices)
            ):
                return False
        return True

    def _fresh(self, index):
        return fresh_temperature(self.hass, self.units[index])

    async def cycle(self, profiles, outdoor, snapshot):
        if not self.running or not self._compatible() or snapshot != self.snapshot():
            self.online = False
            return
        async with self.lock:
            if not self.running or snapshot != self.snapshot():
                return
            now = dt_util.utcnow()
            changes = [
                self._observe(entity, self.hass.states.get(entity), now)
                for entity in self.devices
            ]
            if any(changes):
                await self._save()
            self.allowed = {
                entity
                for i, entity in enumerate(self.devices)
                if self._fresh(i)
                and _eligible(profiles[i], self.hass.states.get(entity))
            }
            if any(profile["mode"] == "other" for profile in profiles):
                self.allowed.clear()
            next_at = self.data["next_at"]
            waiting = self.data["pending"] is not None or (
                next_at is not None and now < dt_util.parse_datetime(next_at)
            )
            units = [
                {
                    **profile,
                    "blocked": bool(
                        waiting or entity not in self.allowed or self._paused(entity)
                    ),
                }
                for entity, profile in zip(self.devices, profiles, strict=True)
            ]
            try:
                command = await control(
                    self.hass,
                    self.entry.data["url"],
                    {"units": units, "outdoor_c": outdoor, "request_id": uuid4().hex},
                )
            except BackendError:
                self.online = False
                return
            self.online = True
            if command is None:
                return
            index = command["index"]
            if not _safe_step(units[index], command):
                self.online = False
                _LOGGER.warning(
                    "Rejected a heating command outside the configured profile"
                )
                return
            entity = self.devices[index]
            settings = self.data["observed"][entity].copy()
            settings[1] = command["to_c"]
            issued = dt_util.utcnow()
            self.data["pending"] = {
                "entity": entity,
                "settings": settings,
                "expires": (issued + READBACK).isoformat(),
            }
            self.data["next_at"] = (issued + INTERVAL).isoformat()
            await self._save()
            if (
                not self.running
                or not self._fresh(index)
                or snapshot != self.snapshot()
                or not self._compatible()
                or dt_util.utcnow() - now > timedelta(seconds=10)
            ):
                self.data["pending"] = None
                await self._save()
                return
            try:
                await self.hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {"entity_id": entity, "temperature": command["to_c"]},
                    blocking=True,
                )
            except HomeAssistantError:
                _LOGGER.warning("Heating command failed, awaiting device readback")
