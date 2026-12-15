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
from homeassistant.util.unit_conversion import (
    PowerConverter,
    TemperatureConverter,
    VolumeFlowRateConverter,
)
from homeassistant.util import dt as dt_util

from .api import BackendError, assess, check_backend, preview
from .inference import PlantEstimator
from .native import NativeControl, SetpointGuard, input_snapshot, shadow_assessment
from .thermal import ThermalModel, unavailable_forecast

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


VENTILATION_INPUTS = {
    "ventilation_flow": ("ventilation_flow_m3_h", "flow"),
    "supply_temperature": ("supply_c", "temperature"),
    "extract_temperature": ("extract_c", "temperature"),
}
OPTIONAL_MAX_AGE = 600


def _thermal_reading(hass, entity_id, now, kind):
    """Snapshot fresh inputs locally; optional failures do not block forecasting."""
    if not entity_id or (state := hass.states.get(entity_id)) is None:
        return None
    age = (now - state.last_reported).total_seconds()
    # Labels must be close to the observation time, not carried-forward values.
    maximum_age = 60 if kind in ("room", "climate") else OPTIONAL_MAX_AGE
    if not 0 <= age <= maximum_age or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    if kind in ("temperature", "room", "climate", "humidity"):
        return _reading(
            hass, entity_id, climate=kind == "climate", humidity=kind == "humidity"
        )
    converter, target = (
        (PowerConverter, "W") if kind == "power" else (VolumeFlowRateConverter, "m³/h")
    )
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if not isinstance(unit, str) or unit not in converter.VALID_UNITS:
        return None
    try:
        value = converter.convert(float(state.state), unit, target)
        return value if math.isfinite(value) and value >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


class ClimatIQCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        self.activity = {}
        self.ventilation = {}
        self.estimator = (
            PlantEstimator(
                short_cycle_minutes=entry.data.get("short_cycle_minutes", 10)
            )
            if any(
                entry.data.get(k)
                for k in (
                    "power_sensor",
                    "compressor_running",
                    "defrost_active",
                    "compressor_frequency",
                )
            )
            else None
        )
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
        self.guard = SetpointGuard(hass, entry) if self.shadow or self.native else None
        self.thermal_models = {
            unit["climate"]: ThermalModel() for unit in entry.data["units"]
        }
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=30),
            # Plant observations change even when every room reading is identical.
            always_update=self.estimator is not None
            or any(entry.data.get(role) for role in VENTILATION_INPUTS),
        )

    def _observe_plant(self, config, now, rate, payload):
        """One observation per outdoor unit. No inferred value enters control."""

        def source(key):
            entity = config.get(key)
            return self.hass.states.get(entity) if entity else None

        def binary(key):
            state = source(key)
            return {"on": True, "off": False}.get(state.state) if state else None

        devices = (self.hass.states.get(u["climate"]) for u in config["units"])
        modes = {device.state if device else None for device in devices}
        heating = "heat" in modes if modes and modes <= {"heat", "off"} else None
        power = source("power_sensor")
        watts = _thermal_reading(self.hass, config.get("power_sensor"), now, "power")
        running = binary("compressor_running")
        frequency = source("compressor_frequency")
        by_frequency = False
        if (
            running is None
            and frequency
            and frequency.attributes.get("device_class") == "frequency"
            and frequency.attributes.get(ATTR_UNIT_OF_MEASUREMENT) == "Hz"
            and 0 <= (now - frequency.last_reported).total_seconds() <= 180
        ):
            try:
                hz = float(frequency.state)
            except (TypeError, ValueError):
                hz = None
            if hz is not None and math.isfinite(hz) and hz >= 0:
                running = hz > 0
                by_frequency = True
        outdoor = _thermal_reading(
            self.hass, config.get("outdoor_temperature"), now, "temperature"
        )
        humidity = _thermal_reading(
            self.hass, config.get("outdoor_humidity"), now, "humidity"
        )
        # A stale reading or a change during the API request invalidates its rate.
        if (
            outdoor is None
            or outdoor != payload["outdoor_c"]
            or humidity != payload["humidity_pct"]
        ):
            rate = None
        result = self.estimator.update(
            now.timestamp(),
            power_w=watts,
            power_at=power.last_reported.timestamp()
            if power and watts is not None
            else None,
            heating=heating,
            running=running,
            defrost=binary("defrost_active"),
            rate=rate,
            humidity_known=humidity is not None,
        )
        if by_frequency:
            result["compressor_source"] = "frequency"
        return {
            **result,
            "humidity_known": humidity is not None,
            "defrost_per_hour": rate if heating is True else None,
        }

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

    async def _async_thermal(self, config, now):
        """Keep optional ML inputs separate from all control and backend payloads."""
        common = {
            "outdoor_c": _thermal_reading(
                self.hass, config.get("outdoor_temperature"), now, "temperature"
            ),
            "power_w": _thermal_reading(
                self.hass, config.get("power_sensor"), now, "power"
            ),
        }
        status = {}
        for role, (key, kind) in VENTILATION_INPUTS.items():
            source = config.get(role)
            common[key] = value = _thermal_reading(self.hass, source, now, kind)
            if not source:
                status[role] = "not_configured"
            elif value is not None:
                status[role] = "fresh"
            elif not (state := self.hass.states.get(source)) or state.state in (
                STATE_UNKNOWN,
                STATE_UNAVAILABLE,
            ):
                status[role] = "missing"
            elif (now - state.last_reported).total_seconds() > OPTIONAL_MAX_AGE:
                status[role] = "stale"
            else:
                status[role] = "invalid"
        self.ventilation = {
            "source_status": status,
            "supply_minus_extract_k": round(common["supply_c"] - common["extract_c"], 3)
            if common["supply_c"] is not None and common["extract_c"] is not None
            else None,
        }
        observations = []
        for unit in config["units"]:
            climate = self.hass.states.get(unit["climate"])
            setpoint = climate.attributes.get("temperature") if climate else None
            if type(setpoint) in (int, float) and math.isfinite(setpoint):
                setpoint = TemperatureConverter.convert(
                    setpoint,
                    self.hass.config.units.temperature_unit,
                    UnitOfTemperature.CELSIUS,
                )
            else:
                setpoint = None
            sensor = unit.get("temperature")
            temperature = _thermal_reading(
                self.hass,
                sensor or unit["climate"],
                now,
                "room" if sensor else "climate",
            )
            source = self.hass.states.get(sensor or unit["climate"])
            hold = (
                temperature is None
                and source is not None
                and 60 < (now - source.last_reported).total_seconds() <= 300
                and _reading(self.hass, source.entity_id, climate=not sensor)
                is not None
            )
            inputs = {
                **common,
                "humidity_pct": _thermal_reading(
                    self.hass, unit.get("humidity"), now, "humidity"
                ),
                "mode": climate.state if climate else None,
                "setpoint_c": setpoint,
                "hold_last_forecast": hold,
                "room_reported_at": source.last_reported.timestamp()
                if source
                else None,
            }
            observations.append((unit["climate"], temperature, inputs))
        return await self.hass.async_add_executor_job(
            self._observe_thermal, now.timestamp(), observations
        )

    def _observe_thermal(self, at, observations):
        """Only CPU/memory work runs here; never access HA states from the worker."""
        forecasts = []
        for climate, temperature, inputs in observations:
            try:
                forecast = self.thermal_models[climate].observe(at, temperature, inputs)
            except Exception:  # Forecasting is optional, never fail a control update.
                _LOGGER.exception(
                    "Room temperature forecasting failed; resetting model"
                )
                self.thermal_models[climate] = ThermalModel()
                forecast = unavailable_forecast("error")
            forecasts.append(forecast)
        return forecasts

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
        if self.guard and self.guard.sources:
            if self.guard.supported is None:
                try:
                    self.guard.supported = await check_backend(self.hass, config["url"])
                except BackendError:
                    self.guard.windows.clear()
            compatible = (
                all(p["mode"] != "other" for p in profiles)
                and self.hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS
            )
            for unit, profile, result in zip(
                config["units"], profiles, results, strict=True
            ):
                if not unit.get("setpoint_margin_c"):
                    continue
                active = (
                    self.shadow or self.native.status(unit["climate"])[0] == "active"
                )
                result["setpoint_margin_status"] = self.guard.apply(
                    unit, profile, now, compatible and active
                )
                result["configured_setpoint_margin_c"] = unit["setpoint_margin_c"]
                result["effective_setpoint_margin_c"] = profile.get(
                    "setpoint_margin_c", 0
                )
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
                    {
                        "outdoor_c": payload["outdoor_c"],
                        "units": [
                            {
                                k: v
                                for k, v in profile.items()
                                if k != "setpoint_margin_c"
                            }
                            for profile in profiles
                        ],
                    },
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
        self.ventilation = {}
        try:
            forecasts = await self._async_thermal(config, dt_util.utcnow())
            for result, forecast in zip(results, forecasts, strict=True):
                result.update(forecast)
        except Exception:  # Also isolate snapshot/executor failures from control.
            _LOGGER.exception("Temperature forecast update failed")
            for result in results:
                result.update(unavailable_forecast("error"))
        if self.estimator is not None:
            try:
                self.activity = self._observe_plant(
                    config, dt_util.utcnow(), rate, payload
                )
            except Exception:
                _LOGGER.exception("Plant observation failed")
                self.activity = {}
                self.estimator = PlantEstimator(
                    short_cycle_minutes=config.get("short_cycle_minutes", 10)
                )
        return results
