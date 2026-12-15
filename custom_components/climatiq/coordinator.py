"""Assess one outdoor system per request. Keep HA identifiers local."""

import asyncio
from collections import deque
from datetime import timedelta
import logging
import math

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import TemperatureConverter
from homeassistant.util import dt as dt_util

from .api import BackendError, assess, preview
from .native import NativeControl, input_snapshot, shadow_assessment

_LOGGER = logging.getLogger(__name__)


def _reading(hass, entity_id, *, climate=False, humidity=False):
    if not entity_id or (state := hass.states.get(entity_id)) is None:
        return None
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    try:
        if climate:
            value = float(state.attributes["current_temperature"])
            unit = hass.config.units.temperature_unit
        else:
            value = float(state.state)
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if not math.isfinite(value):
            return None
        if humidity:
            return value if unit == "%" and 0 <= value <= 100 else None
        if unit not in (
            UnitOfTemperature.CELSIUS,
            UnitOfTemperature.FAHRENHEIT,
            UnitOfTemperature.KELVIN,
        ):
            return None
        return round(
            TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS), 3
        )
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


class ClimatIQCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        self.feedback_lock = asyncio.Lock()
        self.shadow = entry.data.get("shadow_control") is True
        self.native = (
            NativeControl(hass, entry)
            if not self.shadow and entry.data.get("native_control") is True
            else None
        )
        self.samples = {
            unit["climate"]: deque(maxlen=32) for unit in entry.data["units"]
        }
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=30),
            always_update=False,
        )

    def _profile(self, unit, room, now):
        state = self.hass.states.get(unit["climate"])
        attrs = state.attributes if state else {}
        mode = state.state if state and state.state in ("heat", "off") else "other"
        source = self.hass.states.get(unit["temperature"] or unit["climate"])
        samples = self.samples[unit["climate"]]
        if (
            not source
            or room["room_c"] is None
            or not 0 <= (now - source.last_reported).total_seconds() <= 1800
        ):
            samples.clear()
        elif not samples or source.last_reported > samples[-1][0]:
            if samples and source.last_reported - samples[-1][0] > timedelta(
                minutes=30
            ):
                samples.clear()
            samples.append((source.last_reported, room["room_c"]))
        scale = self.hass.config.units.temperature_unit

        def temperature(key):
            value = attrs.get(key)
            if type(value) not in (int, float) or not math.isfinite(value):
                return None
            if key == "target_temp_step":
                return value / 1.8 if scale == UnitOfTemperature.FAHRENHEIT else value
            return TemperatureConverter.convert(value, scale, UnitOfTemperature.CELSIUS)

        step = temperature("target_temp_step")
        if "step_override_c" in unit:
            # Never assume finer resolution than the reported profile.
            override = unit["step_override_c"]
            low = temperature("min_temp")
            step = (
                1.0
                if type(override) in (float, int)
                and override == 1
                and step in (0.5, 1)
                and low is not None
                and low % 1 == 0
                else None
            )
        return {
            "mode": mode,
            "min_c": room["min_c"],
            "max_c": room["max_c"],
            "device_min_c": temperature("min_temp"),
            "device_max_c": temperature("max_temp"),
            "step_c": step,
            "setpoint_c": temperature("temperature"),
            "samples": [
                [round((now - stamp).total_seconds(), 6), value]
                for stamp, value in samples
                if now - stamp <= timedelta(hours=1)
            ],
        }

    async def _async_update_data(self):
        config = self.config_entry.data
        snapshot = self.native.snapshot() if self.native else None
        if self.shadow:
            snapshot = input_snapshot(self.hass, config["units"])
        now = dt_util.utcnow()
        humidity = _reading(self.hass, config["outdoor_humidity"], humidity=True)
        rooms = []
        for unit in config["units"]:
            sensor = unit["temperature"]
            rooms.append(
                {
                    "min_c": unit["min_c"],
                    "max_c": unit["max_c"],
                    "room_c": _reading(
                        self.hass, sensor or unit["climate"], climate=not sensor
                    ),
                }
            )
        payload = {
            "outdoor_c": _reading(self.hass, config["outdoor_temperature"]),
            "humidity_pct": humidity,
            "units": rooms,
        }
        if config.get("enable_preview") or self.native or self.shadow:
            profiles = [
                self._profile(unit, room, now)
                for unit, room in zip(config["units"], rooms, strict=True)
            ]
        try:
            states, rate = await assess(self.hass, config["url"], payload)
        except BackendError as exc:
            raise UpdateFailed("ClimatIQ API unavailable or invalid response") from exc
        results = [
            {
                **room,
                "comfort": state,
                "outdoor_c": payload["outdoor_c"],
                "humidity_pct": humidity,
                "defrost_per_hour": rate,
                "humidity_missing": humidity is None,
            }
            for room, state in zip(rooms, states, strict=True)
        ]
        if self.shadow:
            decisions = await shadow_assessment(
                self.hass, config, profiles, payload["outdoor_c"], snapshot
            )
            for result, decision in zip(results, decisions, strict=True):
                result.update(decision)
        elif config.get("enable_preview"):
            try:
                decisions = await preview(
                    self.hass,
                    config["url"],
                    {"outdoor_c": payload["outdoor_c"], "units": profiles},
                )
            except BackendError:
                decisions = [{"setpoint_c": None, "reason": "unavailable"}] * len(rooms)
            for result, decision in zip(results, decisions, strict=True):
                result.update(
                    preview_c=decision["setpoint_c"], preview_reason=decision["reason"]
                )
        if self.native:
            await self.native.cycle(profiles, payload["outdoor_c"], snapshot)
            for room, unit, profile in zip(
                results, config["units"], profiles, strict=True
            ):
                room["control_step_c"] = profile["step_c"]
                room["automation_state"], room["pause_until"] = self.native.status(
                    unit["climate"]
                )
        return results
