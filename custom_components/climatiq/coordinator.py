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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import (
    PowerConverter,
    TemperatureConverter,
    VolumeFlowRateConverter,
)
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .core.mpc_policy import comfort_target
from .fan_control import quiet_step
from .fan_levels import quiet_feedback
from .api import BackendError, assess, check_backend, preview
from .inference import PlantEstimator
from .economic import compare
from .habitat import Habitat
from .learning import Learning
from .quality import QualityTracker, SiblingEvidence, LAST_KNOWN_MAX_AGE_S
from .planning import Planning
from .reference import Reference
from .native import NativeControl, SetpointGuard, input_snapshot, shadow_assessment
from .thermal import ThermalModel, unavailable_forecast

_LOGGER = logging.getLogger(__name__)


def _shared_device(hass, temperature_id, humidity_id):
    """Only trust a configured sibling with the same registered HA device."""
    if not temperature_id or not humidity_id or temperature_id == humidity_id:
        return None
    registry = er.async_get(hass)
    temperature = registry.async_get(temperature_id)
    humidity = registry.async_get(humidity_id)
    if (
        temperature
        and humidity
        and temperature.device_id
        and not temperature.disabled
        and not humidity.disabled
        and temperature.device_id == humidity.device_id
    ):
        return temperature.device_id
    return None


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
ROOM_HOLD_WITH_ACTIVITY_S = 45 * 60


def _thermal_reading(hass, entity_id, now, kind, max_age_s=OPTIONAL_MAX_AGE):
    """Snapshot fresh inputs locally; optional failures do not block forecasting."""
    if not entity_id or (state := hass.states.get(entity_id)) is None:
        return None
    age = (now - state.last_reported).total_seconds()
    # Labels must be close to the observation time, not carried-forward values.
    maximum_age = 60 if kind in ("room", "climate") else max_age_s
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
        self.mpc_forecast = {}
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
        self.learning = Learning(hass, entry, self.thermal_models)
        self.planning = Planning(hass, entry)
        self.habitat = Habitat(hass, entry) if self.native else None
        self.reference = (
            Reference(hass, entry)
            if self.native and self.native.mpc and entry.data.get("energy_sensor")
            else None
        )
        self.trackers = {}
        self.room_quality = {}
        self.input_quality = {}
        self.suspect = set()
        self.frozen_at = {}
        self.last_good_room = {}
        self.last_heater = {}
        self.sibling_evidence = {}
        self.optional_age = entry.data.get("optional_max_age_s", OPTIONAL_MAX_AGE)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=30),
            # Plant observations change even when every room reading is identical.
            always_update=self.estimator is not None
            or self.planning.configured
            or any(entry.data.get(role) for role in VENTILATION_INPUTS),
        )

    def _observe_plant(self, config, now, rate, payload):
        """One observation per outdoor unit. Possible defrost or idle can veto a fan increase."""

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
            or source.attributes.get("restored")
            or source.attributes.get("assumed_state")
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
        elif source.last_reported == samples[-1][0]:
            # HA can publish a corrected value at the same instant. Replace
            # that point without fabricating a second trend observation.
            samples[-1] = (source.last_reported, room["room_c"])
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

    def _quality(self, unit, now):
        key = unit["climate"]
        source = (
            self.hass.states.get(unit["temperature"])
            if unit.get("temperature")
            else None
        )
        device = self.hass.states.get(key)
        heater = bool(
            device
            and device.state == "heat"
            and not device.attributes.get("assumed_state")
            and not device.attributes.get("restored")
            and self.hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS
            and device.last_updated <= now
        )
        heating = heater and 0 <= (now - device.last_reported).total_seconds() <= 300
        attrs = device.attributes if heating else {}
        # An on-change reading can veto a hold even when too old to diagnose
        # a frozen room sensor. Repeating it advances last_reported in place.
        internal = device.attributes.get("current_temperature") if heater else None
        prior = self.last_heater.pop(key, None)
        if type(internal) in (int, float) and math.isfinite(internal):
            self.last_heater[key] = (device.last_updated, internal)
        else:
            internal = None
        quality = self.trackers.setdefault(("room", key), QualityTracker()).observe(
            source,
            now,
            room=True,
            heating=heating,
            setpoint_c=attrs.get("temperature"),
            internal_c=attrs.get("current_temperature"),
        )
        self.room_quality[key] = quality
        if quality["reason"] == "frozen_with_response":
            self.suspect.add(key)
        elif (
            source
            and quality["status"] in ("fresh", "stable")
            and source.last_changed > self.frozen_at.get(key, now)
        ):
            self.suspect.discard(key)
            self.frozen_at.pop(key, None)
        if key in self.suspect:
            self.frozen_at.setdefault(key, now)
            quality.update(status="suspect", weight=0.0, reason="frozen_with_response")

        # Other channels can postpone a failure rollback. They never add a
        # temperature sample, move its timestamp or authorize extra heating.
        humidity_id = unit.get("humidity")
        shared = _shared_device(self.hass, unit.get("temperature"), humidity_id)
        evidence = self.sibling_evidence.setdefault(key, SiblingEvidence())
        humidity = self.hass.states.get(humidity_id) if shared else None
        active = evidence.observe(source, humidity, shared, now)
        if (
            not source
            or source.attributes.get("unit_of_measurement") != "°C"
            or source.attributes.get("restored")
            or source.attributes.get("assumed_state")
            or quality["status"] in ("missing", "suspect")
        ):
            self.last_good_room.pop(key, None)
            return
        report = (source.last_reported, source.state)
        previous, baseline, veto = self.last_good_room.get(key, (None, None, False))
        if previous != report:
            baseline, veto = None, False
            # The heater may have changed after the room report but before
            # this poll. Use the reading in effect at the room report.
            if (
                internal is not None
                and device.last_updated > source.last_reported
                and prior
                and prior[0] <= source.last_reported
            ):
                baseline = prior[1]
        if baseline is None:
            baseline = internal
        # A rise at the heating unit only vetoes an extension. Never
        # substitute its reading. Latch until a new room report arrives.
        if baseline is not None and internal is not None and internal - baseline >= 2:
            veto = True
        if (
            quality["status"] in ("fresh", "stable", "late")
            and 5 <= float(source.state) <= 35
        ):
            self.last_good_room[key] = (report, baseline, veto)
            return
        if quality["status"] != "stale" or previous != report:
            self.last_good_room.pop(key, None)
            return
        self.last_good_room[key] = (report, baseline, veto)
        age = (now - source.last_reported).total_seconds()
        extended = active and not veto and age > LAST_KNOWN_MAX_AGE_S
        limit = ROOM_HOLD_WITH_ACTIVITY_S if extended else LAST_KNOWN_MAX_AGE_S
        if age > limit:
            self.last_good_room.pop(key, None)
            return
        if not extended and not veto:
            quality.update(
                status="last_known",
                reason="assumed_unchanged",
                control_max_age_s=LAST_KNOWN_MAX_AGE_S,
                weight=0.0,
            )
            return
        quality.update(
            status="holding",
            reason="sibling_activity" if extended else "internal_temperature_rise",
            hold_until_age_s=limit,
            weight=0.0,
        )
        if extended:
            quality["humidity_report_age_s"] = round(
                (now - humidity.last_reported).total_seconds(), 3
            )

    def _optional(self, source, now, kind):
        if not source:
            return None
        state = self.hass.states.get(source)
        q = self.trackers.setdefault(("optional", source), QualityTracker()).observe(
            state, now, max_age_s=self.optional_age
        )
        value = _thermal_reading(self.hass, source, now, kind, self.optional_age)
        if value is None or q["weight"] < 1:
            q["weight"] = 0.0
            value = None
        self.input_quality[source] = q
        return value

    def _air_frame(self, config, now):
        """Keep stale or restored air data out of both learning and control."""

        def stream(mapping, prefix):
            sources = [mapping.get(prefix + key) for key in VENTILATION_INPUTS]
            if not any(sources):
                return {}
            result = {"source_id": "|".join(s or "" for s in sources)}
            for source, (key, kind) in zip(
                sources, VENTILATION_INPUTS.values(), strict=True
            ):
                if not source:
                    continue
                result["flow_m3_h" if kind == "flow" else key] = None
                state = self.hass.states.get(source)
                if (
                    not state
                    or state.attributes.get("restored")
                    or state.attributes.get("assumed_state")
                ):
                    continue
                value = self._optional(source, now, kind)
                if value is not None:
                    result["flow_m3_h" if kind == "flow" else key] = value
            return result

        data = {}
        if central := stream(config, ""):
            data["ventilation"] = central
        local = {
            u["temperature"]: air
            for u in config["units"]
            if u.get("temperature") and (air := stream(u, "local_"))
        }
        if local:
            data["local_ventilation"] = local
        return data

    async def _async_thermal(self, config, now):
        """Keep optional ML inputs separate from all control and backend payloads."""
        common = {
            "outdoor_c": self._optional(
                config.get("outdoor_temperature"), now, "temperature"
            ),
            "power_w": self._optional(config.get("power_sensor"), now, "power"),
        }
        status = {}
        for role, (key, kind) in VENTILATION_INPUTS.items():
            source = config.get(role)
            common[key] = value = self._optional(source, now, kind)
            if not source:
                status[role] = "not_configured"
            elif value is not None:
                status[role] = "fresh"
            elif not (state := self.hass.states.get(source)) or state.state in (
                STATE_UNKNOWN,
                STATE_UNAVAILABLE,
            ):
                status[role] = "missing"
            elif self.input_quality[source]["status"] == "late":
                status[role] = "late"
            elif (now - state.last_reported).total_seconds() > self.optional_age:
                status[role] = "stale"
            else:
                status[role] = "invalid"
        self.ventilation = {
            "source_status": status,
            "quality": {
                role: self.input_quality[config[role]]
                for role in VENTILATION_INPUTS
                if config.get(role)
            },
            "max_age_s": self.optional_age,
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
                "humidity_pct": self._optional(unit.get("humidity"), now, "humidity"),
                "mode": climate.state if climate else None,
                "setpoint_c": setpoint,
                "hold_last_forecast": hold,
                "step_c": unit.get("step_override_c")
                or (
                    climate.attributes.get("target_temp_step")
                    if climate
                    and self.hass.config.units.temperature_unit
                    == UnitOfTemperature.CELSIUS
                    else None
                ),
                "hvac_action": climate.attributes.get(
                    "hvac_action", "off" if climate.state == "off" else "heating"
                )
                if climate
                else None,
                "excluded": isinstance(self.native, NativeControl)
                and self.native.status(unit["climate"])[0] != "active",
                "defrost": bool(
                    config.get("defrost_active")
                    and self.hass.states.is_state(config["defrost_active"], "on")
                ),
                "room_reported_at": source.last_reported.timestamp()
                if source
                else None,
            }
            if unit["climate"] in self.suspect or any(
                state
                and (
                    state.attributes.get("restored")
                    or state.attributes.get("assumed_state")
                )
                for state in (source, climate)
            ):
                temperature = None
                inputs["hold_last_forecast"] = False
            observations.append((unit["climate"], temperature, inputs))
        async with self.learning.lock:
            return await self.hass.async_add_executor_job(
                self._observe_thermal, now.timestamp(), observations
            )

    def _observe_thermal(self, at, observations):
        """Only CPU/memory work runs here; never access HA states from the worker."""
        forecasts = []
        for climate, temperature, inputs in observations:
            try:
                forecast = self.thermal_models[climate].observe(at, temperature, inputs)
                if forecast.get("thermal_status") == "observing":
                    self.learning.record(climate, at, temperature, inputs)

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
        # Assess, plan and display the same band. Saved votes always refer
        # to the original configuration so a preference cannot compound.
        preferences = {
            sensor.climate: sensor.comfort_preference()
            for sensor in self.hass.data.get(DOMAIN, ())
            if sensor.coordinator is self and self.native
        }
        rooms = []
        for unit in config["units"]:
            preference = preferences.get(unit["climate"], {})
            sensor = unit["temperature"]
            if sensor:
                self._quality(unit, now)
            rooms.append(
                {
                    "min_c": preference.get("effective_min_c", unit["min_c"]),
                    "max_c": preference.get("effective_max_c", unit["max_c"]),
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
        await self.planning.update(now)
        diagnostics = [{} for _ in rooms]
        if self.habitat:
            try:
                diagnostics = await self.habitat.update(
                    now,
                    rooms,
                    profiles,
                    self.suspect,
                    _thermal_reading(
                        self.hass,
                        config.get("outdoor_temperature"),
                        now,
                        "temperature",
                        1800,
                    ),
                    _thermal_reading(
                        self.hass, config.get("power_sensor"), now, "power", 300
                    ),
                    self.planning.plan,
                    self.native,
                    self._air_frame(config, now),
                )
            except Exception:
                _LOGGER.exception(
                    "Building planner failed, using normal comfort limits"
                )
                diagnostics = [{"building_status": "error"} for _ in rooms]
        try:
            states, rate = await assess(self.hass, config["url"], payload)
        except BackendError as exc:
            raise UpdateFailed("ClimatIQ API unavailable or invalid response") from exc
        results = [
            {
                **room,
                **info,
                "comfort": state,
                "outdoor_c": payload["outdoor_c"],
                "humidity_pct": humidity,
                "defrost_per_hour": rate,
                "humidity_missing": humidity is None,
            }
            for room, state, info in zip(rooms, states, diagnostics, strict=True)
        ]
        if self.shadow or self.native:
            for unit, profile in zip(config["units"], profiles, strict=True):
                quality = self.room_quality.get(unit["climate"], {})
                if (
                    quality.get("status") == "last_known"
                    and profile["mode"] == "heat"
                    and profile["samples"]
                    and 300 < profile["samples"][-1][0] <= LAST_KNOWN_MAX_AGE_S
                ):
                    profile["last_known"] = True
                if unit["climate"] in self.suspect:
                    profile["samples"] = []
                    self.samples[unit["climate"]].clear()
            if isinstance(self.native, NativeControl):
                self.native.suspect = self.suspect.copy()
                self.native.last_known = {
                    k
                    for k, q in self.room_quality.items()
                    if q["status"] == "last_known"
                }
                self.native.holding = {
                    k for k, q in self.room_quality.items() if q["status"] == "holding"
                }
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
                margin = unit.get("setpoint_margin_c", 0)
                reduction = unit.get("setpoint_reduction_c", 0)
                if not (margin or reduction):
                    continue
                entity = unit["climate"]
                active = self.shadow or self.native.status(entity)[0] == "active"
                # A lowering-only allowance can never authorize a higher target.
                reducing = bool(
                    profile["samples"] and profile["samples"][-1][1] > profile["max_c"]
                )
                limit = max(margin, reduction) if reducing else margin
                if config.get("adaptive_range") and profile["samples"]:
                    direction = "reduce" if reducing else "raise"
                    suggestion = self.learning.suggestions.get(entity, {})
                    learned = suggestion.get("directional_margin_c", {}).get(direction)
                    step = profile["step_c"]
                    supported = (
                        (learned // step) * step if learned and step in (0.5, 1) else 0
                    )
                    limit = min(supported, limit)
                if reducing and result.get("occupancy_plan", {}).get("mode") in (
                    "away",
                    "vacation",
                ):
                    limit = 0
                result["setpoint_margin_status"] = self.guard.apply(
                    {**unit, "setpoint_margin_c": limit},
                    profile,
                    now,
                    compatible and active,
                )
                result["configured_setpoint_margin_c"] = margin
                if reduction:
                    result["configured_setpoint_reduction_c"] = reduction
                result["effective_setpoint_margin_c"] = profile.get(
                    "setpoint_margin_c", 0
                )
                if isinstance(self.native, NativeControl):
                    if (
                        self.native.mpc
                        and result["setpoint_margin_status"] == "within_band"
                    ):
                        profile["mpc_raise_margin_c"] = limit
                    # Reserve the gentler step even while its evidence accumulates.
                    self.native.selection.reserve_reduction(
                        entity,
                        profile,
                        max(margin, reduction) if reducing else 0,
                        limit,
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
        for result, unit in zip(results, config["units"], strict=True):
            key = unit["climate"]
            if key in self.room_quality:
                result["room_sensor_quality"] = self.room_quality[key]
            result.update(self.learning.diagnostics(key, payload["outdoor_c"]))
        economics = []
        if self.planning.configured and (self.native or self.shadow):
            current = dt_util.utcnow()
            watts = _thermal_reading(
                self.hass, config.get("power_sensor"), current, "power", 300
            )
            economics = await compare(
                self.hass,
                config,
                self.planning.plan,
                results,
                profiles,
                self.learning,
                current,
                watts,
            )
            for i, result in enumerate(results):
                result["economic_decision"] = {
                    **(
                        economics[i]
                        if economics
                        else {"action": "hold", "reason": "comparison_unavailable"}
                    ),
                    "control_enabled": config.get("economic_control") is True
                    and bool(self.native),
                }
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
        if isinstance(self.native, NativeControl):
            self.native.economics = economics
            if config.get("automatic_selection"):
                self.native.selection.passive_samples = {
                    u["climate"]: info["building_model"]["passive_samples"]
                    for u, info in zip(config["units"], diagnostics, strict=True)
                    if "passive_samples" in info.get("building_model", {})
                }
                self.native.selection.home = all(
                    info.get("occupancy_plan", {}).get("mode") == "home"
                    for info in diagnostics
                )
                self.native.selection.watts = _thermal_reading(
                    self.hass, config.get("power_sensor"), dt_util.utcnow(), "power", 75
                )
                self.native.selection.inhibited = self.activity.get(
                    "defrost_state"
                ) in ("possible", "active")
            if self.native.mpc:
                current = dt_util.utcnow()
                self.native.mpc.air = {
                    u["climate"]: info["building_model"]["ventilation"]
                    for u, info in zip(config["units"], diagnostics, strict=True)
                    if info.get("building_model", {})
                    .get("ventilation", {})
                    .get("status")
                    == "validated"
                }
                self.native.mpc.return_bands = {
                    unit["climate"]: detail["occupancy_plan"]
                    for unit, detail in zip(config["units"], diagnostics, strict=True)
                    if detail.get("occupancy_plan", {}).get("resume_ts")
                    and detail["occupancy_plan"]["resume_ts"] > current.timestamp()
                }
                self.native.mpc.prepare(
                    current,
                    _thermal_reading(
                        self.hass, config.get("power_sensor"), current, "power", 1800
                    ),
                    _thermal_reading(
                        self.hass,
                        config.get("outdoor_temperature"),
                        current,
                        "temperature",
                        1800,
                    ),
                    self.planning.plan,
                    self.activity.get("defrost_state") in ("possible", "active"),
                )
            if config.get("fan_control") is True:
                fan = self.native.fan
                fan.targets = {
                    u["climate"]: comfort_target(p, preferences.get(u["climate"], {}))
                    for u, p in zip(config["units"], profiles, strict=True)
                }
                current = dt_util.utcnow()
                fan.watts = _thermal_reading(
                    self.hass, config.get("power_sensor"), current, "power", 75
                )
                fan.outdoor = _thermal_reading(
                    self.hass, config.get("outdoor_temperature"), current, "temperature"
                )
                fan.inhibited = (
                    self.activity.get("defrost_state") in ("possible", "active")
                    or self.activity.get("compressor_state") == "idle"
                )
        if self.shadow:
            decisions = await shadow_assessment(
                self.hass, config, profiles, payload["outdoor_c"], snapshot
            )
            for unit, profile, result, decision in zip(
                config["units"], profiles, results, decisions, strict=True
            ):
                result.update(decision)
                if (
                    unit.get("quiet_control")
                    and decision["shadow_state"] == "hold"
                    and self.activity.get("defrost_state") not in ("possible", "active")
                    and self.activity.get("compressor_state") != "idle"
                ):
                    entity = unit["climate"]
                    sensor = next(
                        (
                            s
                            for s in self.hass.data.get(DOMAIN, ())
                            if s.coordinator is self and s.climate == entity
                        ),
                        None,
                    )
                    records = (
                        sensor.comfort_records
                        if sensor and sensor.comfort_storage_valid
                        else None
                    )
                    proposal = quiet_step(
                        self.hass,
                        config,
                        unit,
                        profile,
                        comfort_target(
                            profile, sensor.comfort_preference() if sensor else {}
                        ),
                        now,
                        quiet_feedback(self.config_entry, entity, now, records=records),
                    )
                    if proposal is not None:
                        result["fan_decision"] = {"reason": "shadow", "quiet": proposal}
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
                                if k
                                not in (
                                    "setpoint_margin_c",
                                    "last_known",
                                    "mpc_raise_margin_c",
                                )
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
            if isinstance(self.native, NativeControl) and self.native.mpc:
                if not self.native.mpc.forecast:
                    await self.native.mpc.publish()
                self.mpc_forecast = self.native.mpc.forecast
                plans = self.native.mpc.room_plans()
                for result, unit in zip(results, config["units"], strict=True):
                    result["mpc_decision"] = self.native.mpc.diagnostics
                    if unit["climate"] in plans:
                        result["mpc_plan"] = plans[unit["climate"]]
            for room, unit, profile in zip(
                results, config["units"], profiles, strict=True
            ):
                if "economic_decision" in room:
                    room["economic_decision"]["relay"] = (
                        self.native.economic_status.get(unit["climate"], "idle")
                    )
                if (
                    isinstance(self.native, NativeControl)
                    and config.get("fan_control") is True
                ):
                    room["fan_decision"] = self.native.fan.diagnostics.get(
                        unit["climate"], {"reason": "blocked"}
                    )
                room["control_step_c"] = profile["step_c"]
                room["automation_state"], room["pause_until"] = self.native.status(
                    unit["climate"]
                )
                if isinstance(
                    self.native, NativeControl
                ) and self.native.unverified_device(unit["climate"]):
                    room["automation_reason"] = "unverified_device"
        if self.planning.configured:
            self.planning.summary["room_decisions"] = [
                {"unit": i + 1, **room["economic_decision"]}
                for i, room in enumerate(results)
                if "economic_decision" in room
            ][:16]
        await self.learning.save()
        if self.reference:
            await self.reference.update(self.native.mpc, profiles, results)
        return results
