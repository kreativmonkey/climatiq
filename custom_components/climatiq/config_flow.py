"""Configure one ClimatIQ installation per config entry."""

from __future__ import annotations

import math
from typing import Any
from uuid import uuid4

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import valid_entity_id
from homeassistant.data_entry_flow import FlowResult, section
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector
from homeassistant.util.unit_conversion import TemperatureConverter
from homeassistant.util import dt as dt_util

from . import DOMAIN, _revoke_starts, legacy_entry, native_enabled, quiet
from .api import BackendError, check_backend, normalize_url, suggest_url


def _sensor_selector(device_class: str) -> selector.EntitySelector:
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain="sensor", device_class=device_class)
    )


class _EconomicNumberSelector(selector.NumberSelector):
    """Preserve raw optional tariff/load values for strict validation."""

    def __call__(self, data: Any) -> Any:
        return data


class _EconomicBooleanSelector(selector.BooleanSelector):
    """Preserve raw opt-in values so truthy numbers are not accepted as bools."""

    def __call__(self, data: Any) -> Any:
        return data


_OBSERVATION_INPUTS = {
    "ventilation_flow": "volume_flow_rate",
    "supply_temperature": "temperature",
    "extract_temperature": "temperature",
    "compressor_running": None,
    "compressor_frequency": "frequency",
    "defrost_active": None,
}

_LOCAL_AIR = {
    "local_ventilation_flow": "volume_flow_rate",
    "local_supply_temperature": "temperature",
    "local_extract_temperature": "temperature",
}

_LEARNING_INPUTS = {
    "weather_entity": "weather",
    "price_entity": "sensor",
    "pv_entity": "sensor",
    "pv_tomorrow_entity": "sensor",
    "surplus_entity": "sensor",
}

_ECONOMIC_INPUTS = (
    "mpc_control",
    "economic_control",
    "base_load_kw",
    "export_eur_kwh",
    "fixed_eur_kwh",
)

_FAN_DEFAULTS = {
    "fan_min_percent": 20,
    "fan_max_percent": 40,
    "fan_start_hour": 8,
    "fan_end_hour": 20,
}
_FAN_INPUTS = (
    "fan_control",
    "fan_exploration",
    *_FAN_DEFAULTS,
)


def _observation_section():
    fields = {
        vol.Optional(field): _sensor_selector(kind)
        if kind
        else selector.EntitySelector(
            selector.EntitySelectorConfig(domain="binary_sensor")
        )
        for field, kind in _OBSERVATION_INPUTS.items()
    }
    fields[vol.Optional("short_cycle_minutes")] = selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=1,
            max=60,
            step=1,
            unit_of_measurement="min",
            mode=selector.NumberSelectorMode.BOX,
        )
    )
    return section(vol.Schema(fields), {"collapsed": True})


class ClimatIQConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Collect installation settings and then settings for each indoor unit."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._climates: list[str] = []
        self._units: list[dict[str, Any]] = []
        self._existing: config_entries.ConfigEntry | None = None
        self._templates: list[dict[str, Any]] = []
        self._room_index = 0
        self._control_release_confirmed = False
        self._quick_control = False

    def _used_climates(self) -> set[str]:
        return {
            unit["climate"]
            for entry in self._async_current_entries()
            if entry is not self._existing
            for unit in entry.data.get("units", [])
        }

    def _is_sensor(self, entity_id: str | None, device_class: str) -> bool:
        if entity_id is None:
            return True
        if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
            return False
        if (state := self.hass.states.get(entity_id)) is not None:
            return state.attributes.get("device_class") == device_class
        if (entry := er.async_get(self.hass).async_get(entity_id)) is not None:
            return (entry.device_class or entry.original_device_class) == device_class
        return False

    def _area(self, entity_id: str) -> str | None:
        if (entry := er.async_get(self.hass).async_get(entity_id)) is None:
            return None
        if entry.area_id is not None:
            return entry.area_id
        if entry.device_id and (
            device := dr.async_get(self.hass).async_get(entry.device_id)
        ):
            return device.area_id
        return None

    def _observation_error(self, values):
        used = set()
        registry = er.async_get(self.hass)
        for field, kind in _OBSERVATION_INPUTS.items():
            source = values.get(field)
            if source is None:
                continue
            if not isinstance(source, str) or source in used:
                return "duplicate_observation"
            used.add(source)
            entry = registry.async_get(source)
            if entry and entry.platform == DOMAIN:
                return "derived_metric_input"
            if kind is not None:
                if not self._is_sensor(source, kind):
                    return "invalid_observation"
            elif not source.startswith("binary_sensor.") or (
                self.hass.states.get(source) is None and entry is None
            ):
                return "invalid_observation"
        minutes = values.get("short_cycle_minutes", 10)
        if (
            type(minutes) not in (int, float)
            or not 1 <= minutes <= 60
            or int(minutes) != minutes
        ):
            return "invalid_cycle_duration"
        return None

    def _metric_sensor_error(self, entity_id: str | None, kind: str) -> str | None:
        """Accept optional source meters, never our own derived sensor outputs."""
        if entity_id is None:
            return None
        error = f"invalid_{kind}_sensor"
        if not isinstance(entity_id, str) or not entity_id.startswith("sensor."):
            return error
        entry = er.async_get(self.hass).async_get(entity_id)
        state = self.hass.states.get(entity_id)
        attrs = state.attributes if state is not None else {}
        if (
            (entry is not None and entry.platform == DOMAIN)
            or "climatiq_system" in attrs
            or "climatiq_metric" in attrs
        ):
            return "derived_metric_input"
        device_class = attrs.get("device_class")
        if device_class is None and entry is not None:
            device_class = entry.device_class or entry.original_device_class
        if device_class != kind:
            return error
        if state is not None and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            units = ("Wh", "kWh", "MWh") if kind == "energy" else ("W", "kW", "MW")
            if attrs.get("unit_of_measurement") not in units:
                return error
            if kind == "energy" and attrs.get("state_class") not in (
                "total",
                "total_increasing",
            ):
                return error
        return None

    def _fan_feedback_valid(self, entity_id: Any, taken: set) -> bool:
        """An existing source sensor of any kind, not a room input or our own."""
        if (
            not isinstance(entity_id, str)
            or not entity_id.startswith("sensor.")
            or entity_id in taken
        ):
            return False
        entry = er.async_get(self.hass).async_get(entity_id)
        state = self.hass.states.get(entity_id)
        if (entry is not None and entry.platform == DOMAIN) or (
            state is not None
            and (
                "climatiq_system" in state.attributes
                or "climatiq_metric" in state.attributes
            )
        ):
            return False
        return state is not None or entry is not None

    def _is_presence(self, entity_id: Any) -> bool:
        if not isinstance(entity_id, str) or not entity_id.startswith("binary_sensor."):
            return False
        return (
            self.hass.states.get(entity_id) is not None
            or er.async_get(self.hass).async_get(entity_id) is not None
        )

    def _suggest_temperature(self, climate: str) -> str | None:
        if (area := self._area(climate)) is None:
            return None
        registry = er.async_get(self.hass)
        candidates = {
            entity_id
            for entity_id in self.hass.states.async_entity_ids("sensor")
            if entity_id != self._data["outdoor_temperature"]
            and self._is_sensor(entity_id, "temperature")
            and self._area(entity_id) == area
            and (
                (entry := registry.async_get(entity_id)) is None
                or entry.disabled_by is None
            )
        }
        return next(iter(candidates)) if len(candidates) == 1 else None

    async def async_step_reconfigure(self, user_input=None) -> FlowResult:
        """Keep indoor unit identities stable when revising measurements."""
        self._existing = self._get_reconfigure_entry()
        if legacy_entry(self._existing):
            return self.async_abort(reason="legacy_entry")
        return await self.async_step_user(user_input)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Select the backend and indoor units belonging to one installation."""
        errors: dict[str, str] = {}
        existing = self._existing
        previous = dict(existing.data) if existing else {}
        previous.pop("controller_status", None)
        if existing and not native_enabled(previous):
            _revoke_starts(previous)
        if existing and user_input and user_input.get("control_only") is True:
            self._data = previous
            self._units = [dict(unit) for unit in existing.data.get("units", [])]
            self._quick_control = True
            self._control_release_confirmed = False
            return await self.async_step_control_mode()
        if existing and user_input and user_input.get("learning_only") is True:
            return await self.async_step_learning_options()
        if user_input is not None:
            # During reconfiguration, this selection contains additions only.
            self._control_release_confirmed = False
            climates = user_input.get("climate", [])
            old_climates = [unit["climate"] for unit in previous.get("units", [])]
            if not climates and not existing:
                errors["climate"] = "no_units"
            elif (
                len(climates) != len(set(climates))
                or set(climates) & self._used_climates()
                or set(climates) & set(old_climates)
            ):
                errors["climate"] = "duplicate_climate"
            elif any(not self._known_climate(entity_id) for entity_id in climates):
                errors["climate"] = "invalid_climate"
            name = user_input["name"].strip()
            if not name:
                errors["name"] = "invalid_name"
            for field, device_class in (
                ("outdoor_temperature", "temperature"),
                ("outdoor_humidity", "humidity"),
            ):
                if not self._is_sensor(user_input.get(field), device_class):
                    errors[field] = "invalid_sensor"
            observations = user_input.get("observations")
            if observations is not None:
                if error := self._observation_error(observations):
                    errors["base"] = error
            for kind in ("energy", "power"):
                field = f"{kind}_sensor"
                if error := self._metric_sensor_error(user_input.get(field), kind):
                    errors[field] = error
            try:
                raw_reference = user_input.get(
                    "reference_c", previous.get("reference_c", 20.0)
                )
                if isinstance(raw_reference, bool):
                    raise ValueError
                reference_c = float(raw_reference)
                if not math.isfinite(reference_c) or not 5 <= reference_c <= 35:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                errors["reference_c"] = "invalid_reference_c"
            area = user_input.get("heated_area_m2")
            if area is not None and (
                type(area) not in (int, float) or not 1 <= area <= 100000
            ):
                errors["heated_area_m2"] = "invalid_heated_area"
            native_control = bool(existing and user_input.get("native_control", False))
            shadow_control = user_input.get("shadow_control", False)
            if shadow_control and native_control:
                errors["shadow_control"] = "shadow_controller_conflict"
            if native_control:
                if self.hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS:
                    errors["native_control"] = "native_celsius_required"
            try:
                url = normalize_url(user_input["url"])
            except ValueError:
                errors["url"] = "invalid_url"
            if not errors:
                try:
                    await check_backend(self.hass, url)
                except BackendError:
                    errors["base"] = "cannot_connect"
                else:
                    self._data = {
                        **previous,
                        "url": url,
                        "name": name,
                        "outdoor_temperature": user_input.get("outdoor_temperature"),
                        "outdoor_humidity": user_input.get("outdoor_humidity"),
                        "enable_preview": user_input.get("enable_preview", False),
                        "shadow_control": shadow_control,
                        "energy_sensor": user_input.get("energy_sensor"),
                        "power_sensor": user_input.get("power_sensor"),
                        "reference_c": reference_c,
                    }
                    if area is not None:
                        self._data["heated_area_m2"] = area
                    else:
                        self._data.pop("heated_area_m2", None)
                    if observations is not None:
                        for field in _OBSERVATION_INPUTS:
                            self._data[field] = observations.get(field)
                        self._data["short_cycle_minutes"] = int(
                            observations.get("short_cycle_minutes", 10)
                        )
                    if existing:
                        self._data["native_control"] = native_control
                    self._templates = [
                        {**unit, "slot": unit.get("slot", index)}
                        for index, unit in enumerate(previous.get("units", []))
                    ]
                    self._templates.extend(
                        {
                            "climate": climate,
                            "slot": uuid4().hex if existing else index,
                        }
                        for index, climate in enumerate(climates)
                    )
                    self._climates = [unit["climate"] for unit in self._templates]
                    self._units = []
                    self._room_index = 0
                    return await self.async_step_room()

        fields = {vol.Required("url"): str, vol.Required("name"): str}
        fields[vol.Optional("climate") if existing else vol.Required("climate")] = (
            selector.EntitySelector(
                selector.EntitySelectorConfig(domain="climate", multiple=True)
            )
        )
        fields[vol.Optional("outdoor_temperature")] = _sensor_selector("temperature")
        fields[vol.Optional("outdoor_humidity")] = _sensor_selector("humidity")
        for kind in ("energy", "power"):
            fields[vol.Optional(f"{kind}_sensor")] = selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor",
                    device_class=kind,
                    exclude_entities=[
                        entity.entity_id
                        for entity in er.async_get(self.hass).entities.values()
                        if entity.platform == DOMAIN
                    ],
                )
            )
        fields[
            vol.Optional("reference_c", default=previous.get("reference_c", 20.0))
        ] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=5,
                max=35,
                step="any",
                unit_of_measurement="°C",
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        fields[vol.Optional("heated_area_m2")] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1,
                max=100000,
                step="any",
                unit_of_measurement="m²",
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        fields[vol.Optional("enable_preview", default=False)] = (
            selector.BooleanSelector()
        )
        fields[vol.Optional("shadow_control", default=False)] = (
            selector.BooleanSelector()
        )
        fields[vol.Optional("observations")] = _observation_section()
        if existing:
            fields[vol.Optional("learning_only", default=False)] = (
                selector.BooleanSelector()
            )
            fields[vol.Optional("control_only", default=False)] = (
                selector.BooleanSelector()
            )
            fields[vol.Optional("native_control", default=False)] = (
                selector.BooleanSelector()
            )
        suggestions = user_input
        if suggestions is None:
            suggestions = (
                {key: value for key, value in previous.items() if value is not None}
                if existing
                else {"url": suggest_url(self.hass)}
            )
            if existing:
                suggestions["climate"] = []
            suggestions["observations"] = {
                **{
                    field: previous[field]
                    for field in _OBSERVATION_INPUTS
                    if previous.get(field)
                },
                "short_cycle_minutes": previous.get("short_cycle_minutes", 10),
            }
        return self.async_show_form(
            step_id="reconfigure" if existing else "user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), suggestions
            ),
            errors=errors,
        )

    async def async_step_learning_options(self, user_input=None) -> FlowResult:
        """Change optional context only; preserve every existing control permission."""
        if not self._existing:
            return self.async_abort(reason="learning_reconfigure_required")
        previous = self._existing.data
        errors = {}
        if user_input is not None:
            registry = er.async_get(self.hass)
            for field, domain in _LEARNING_INPUTS.items():
                entity = user_input.get(field)
                if entity is None:
                    continue
                if (
                    not isinstance(entity, str)
                    or not valid_entity_id(entity)
                    or entity.split(".", 1)[0] != domain
                ):
                    errors[field] = "invalid_learning_entity"
                    continue
                state = self.hass.states.get(entity)
                registered = registry.async_get(entity)
                if (registered and registered.platform == DOMAIN) or (
                    state
                    and any(
                        key in state.attributes
                        for key in ("climatiq_system", "climatiq_metric")
                    )
                ):
                    errors[field] = "derived_metric_input"
                elif (
                    state is None
                    and registered is None
                    and entity != previous.get(field)
                ):
                    errors[field] = "invalid_learning_entity"
            age = user_input.get("optional_max_age_s", 600)
            if (
                type(age) not in (int, float)
                or not math.isfinite(age)
                or not 60 <= age <= 3600
                or int(age) != age
            ):
                errors["optional_max_age_s"] = "invalid_optional_max_age"
            predictive = user_input.get("mpc_control", False)
            if type(predictive) is not bool:
                errors["mpc_control"] = "invalid_mpc_control"
            economic_control = user_input.get("economic_control", False)
            if type(economic_control) is not bool:
                errors["economic_control"] = "invalid_economic_control"
            economic_values = {}
            for field in ("base_load_kw", "export_eur_kwh", "fixed_eur_kwh"):
                value = user_input.get(field)
                maximum = 100 if field == "base_load_kw" else 5
                if value is not None and (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not 0 <= value <= maximum
                ):
                    errors[field] = "invalid_economic_value"
                elif value is not None:
                    economic_values[field] = float(value)
            if (
                "fixed_eur_kwh" in economic_values
                and user_input.get("price_entity") is not None
            ):
                errors["fixed_eur_kwh"] = "fixed_tariff_conflict"
            fan_control = user_input.get("fan_control", False)
            fan_exploration = user_input.get("fan_exploration", False)
            if type(fan_control) is not bool:
                errors["fan_control"] = "invalid_fan_control"
            if type(fan_exploration) is not bool:
                errors["fan_exploration"] = "invalid_fan_exploration"
            elif fan_exploration and fan_control is not True:
                errors["fan_exploration"] = "fan_exploration_requires_control"
            fan_values = {}
            for field, default in _FAN_DEFAULTS.items():
                value = user_input.get(field)
                if value is None:
                    continue
                minimum, maximum = {
                    "fan_min_percent": (1, 99),
                    "fan_max_percent": (20, 100),
                    "fan_start_hour": (0, 23),
                    "fan_end_hour": (1, 24),
                }[field]
                if (
                    type(value) is not int
                    or isinstance(value, bool)
                    or not minimum <= value <= maximum
                ):
                    errors[field] = "invalid_fan_schedule"
                else:
                    fan_values[field] = value
            if (
                "fan_start_hour" in fan_values
                and "fan_end_hour" in fan_values
                and fan_values["fan_start_hour"] >= fan_values["fan_end_hour"]
            ):
                errors["fan_end_hour"] = "invalid_fan_schedule"
            if (
                "fan_min_percent" in fan_values
                and "fan_max_percent" in fan_values
                and fan_values["fan_min_percent"] >= fan_values["fan_max_percent"]
            ):
                errors["fan_max_percent"] = "invalid_fan_schedule"
            if not errors:
                data = dict(self._existing.data)
                if not native_enabled(data):
                    _revoke_starts(data)
                for field in _LEARNING_INPUTS:
                    data.pop(field, None)
                    if user_input.get(field) is not None:
                        data[field] = user_input[field]
                data.update(optional_max_age_s=int(age))
                for field in _ECONOMIC_INPUTS:
                    data.pop(field, None)
                if predictive:
                    data["mpc_control"] = True
                if economic_control:
                    data["economic_control"] = True
                data.update(economic_values)
                for field in _FAN_INPUTS:
                    data.pop(field, None)
                if fan_control:
                    data["fan_control"] = True
                if fan_exploration:
                    data["fan_exploration"] = True
                for field, value in fan_values.items():
                    if previous.get(field) is not None or value != _FAN_DEFAULTS[field]:
                        data[field] = value
                return self.async_update_reload_and_abort(self._existing, data=data)
        fields = {
            vol.Optional(field): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=domain)
            )
            for field, domain in _LEARNING_INPUTS.items()
        }
        fields[vol.Optional("optional_max_age_s", default=600)] = (
            selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=60,
                    max=3600,
                    step=1,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            )
        )
        fields[vol.Optional("mpc_control", default=False)] = _EconomicBooleanSelector()
        fields[vol.Optional("economic_control", default=False)] = (
            _EconomicBooleanSelector()
        )
        for field, maximum in (
            ("base_load_kw", 100),
            ("export_eur_kwh", 5),
            ("fixed_eur_kwh", 5),
        ):
            fields[vol.Optional(field)] = _EconomicNumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=maximum,
                    step="any",
                    unit_of_measurement="kW" if field == "base_load_kw" else "€/kWh",
                    mode=selector.NumberSelectorMode.BOX,
                )
            )
        fields[vol.Optional("fan_control", default=False)] = _EconomicBooleanSelector()
        fields[vol.Optional("fan_exploration", default=False)] = (
            _EconomicBooleanSelector()
        )
        fields[vol.Optional("fan_max_percent", default=40)] = _EconomicNumberSelector(
            selector.NumberSelectorConfig(
                min=20,
                max=100,
                step=1,
                unit_of_measurement="%",
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        fields[vol.Optional("fan_min_percent", default=20)] = _EconomicNumberSelector(
            selector.NumberSelectorConfig(
                min=1,
                max=99,
                step=1,
                unit_of_measurement="%",
                mode=selector.NumberSelectorMode.BOX,
            )
        )
        for field, minimum, maximum, default in (
            ("fan_start_hour", 0, 23, 8),
            ("fan_end_hour", 1, 24, 20),
        ):
            fields[vol.Optional(field, default=default)] = _EconomicNumberSelector(
                selector.NumberSelectorConfig(
                    min=minimum,
                    max=maximum,
                    step=1,
                    unit_of_measurement="h",
                    mode=selector.NumberSelectorMode.BOX,
                )
            )
        return self.async_show_form(
            step_id="learning_options",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields),
                user_input
                if user_input is not None
                else {
                    **{
                        field: previous[field]
                        for field in _LEARNING_INPUTS
                        if previous.get(field) is not None
                    },
                    "optional_max_age_s": previous.get("optional_max_age_s", 600),
                    **(
                        {"mpc_control": True}
                        if previous.get("mpc_control") is True
                        else {}
                    ),
                    **(
                        {"economic_control": True}
                        if previous.get("economic_control") is True
                        else {}
                    ),
                    **{
                        field: previous[field]
                        for field in ("base_load_kw", "export_eur_kwh", "fixed_eur_kwh")
                        if previous.get(field) is not None
                    },
                    **{
                        field: previous[field]
                        for field in _FAN_INPUTS
                        if previous.get(field) is not None
                    },
                },
            ),
            errors=errors,
        )

    def _known_climate(self, entity_id):
        return entity_id.startswith("climate.") and (
            self.hass.states.get(entity_id) is not None
            or er.async_get(self.hass).async_get(entity_id) is not None
        )

    async def _automatic_heat_choices(self):
        """Exclude known pauses, exclusions, readback failures and stale devices.

        Only explicit mappings are used for previous controllers; unknown
        pause data blocks selection conservatively. This never clears a pause.
        """
        from .ha_host import controller_store

        devices = {unit["climate"] for unit in self._units}
        blocked = set()
        try:
            saved = (
                await controller_store(self.hass, self._existing.entry_id).async_load()
                or {}
            )
            pauses = saved.get("paused", {})
            if not isinstance(pauses, dict):
                return []
            for entity, until in pauses.items():
                parsed = (
                    dt_util.parse_datetime(until) if isinstance(until, str) else None
                )
                if (
                    parsed is None
                    or parsed.utcoffset() is None
                    or parsed > dt_util.utcnow()
                ):
                    blocked.add(entity)
            if saved.get("pending"):
                blocked.update(devices)
        except (OSError, ValueError, TypeError, AttributeError):
            return []
        for state in self.hass.states.async_all("sensor"):
            attrs = state.attributes
            if attrs.get("climate_entity") in devices and (
                attrs.get("automation_state") == "paused"
                or (
                    attrs.get("automation_state") == "blocked"
                    and attrs.get("climatiq_system") != self._existing.entry_id
                )
                or attrs.get("pause_until")
            ):
                blocked.add(attrs["climate_entity"])
            heads = attrs.get("managed_heads")
            if isinstance(heads, (list, tuple)):
                for field in ("paused_heads", "excluded_heads"):
                    entries = attrs.get(field, {})
                    if not isinstance(entries, (dict, list, tuple)):
                        blocked.update(
                            entity
                            for entity in devices
                            if entity.split(".", 1)[1] in heads
                        )
                    else:
                        blocked.update(
                            entity
                            for entity in devices
                            if entity.split(".", 1)[1] in heads
                            and entity.split(".", 1)[1] in entries
                        )
        return sorted(
            entity
            for entity in devices - blocked
            if (
                (state := self.hass.states.get(entity)) is not None
                and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
                and isinstance(state.attributes.get("hvac_modes"), (list, tuple))
                and all(
                    isinstance(mode, str) for mode in state.attributes["hvac_modes"]
                )
                and {"heat", "off"} <= set(state.attributes["hvac_modes"])
            )
        )

    def _control_enable_valid(self, entity):
        return (
            isinstance(entity, str)
            and entity.split(".", 1)[0] in ("input_boolean", "binary_sensor")
            and (
                self.hass.states.get(entity) is not None
                or er.async_get(self.hass).async_get(entity) is not None
            )
        )

    async def _control_preflight(self):
        """Final permission checks; never clear another controller or a pause."""
        errors = {}
        climates = [unit["climate"] for unit in self._units]
        if len(set(climates)) != len(climates) or set(climates) & self._used_climates():
            errors["base"] = "duplicate_climate"
        automatic = self._data.get("automatic_heat", [])
        if automatic:
            try:
                await check_backend(
                    self.hass, self._data["url"], require_heat_start=True
                )
            except BackendError:
                errors["base"] = "heat_start_not_supported"
            choices = await self._automatic_heat_choices()
            if (
                not isinstance(automatic, list)
                or any(
                    not isinstance(entity, str) or entity not in choices
                    for entity in automatic
                )
                or len(automatic) != len(set(automatic))
            ):
                errors["base"] = "invalid_automatic_heat"
        # These synchronous checks run AFTER every awaited read. A switch or
        # competing controller changing during backend checks cannot slip by.
        if self._data.get("native_control"):
            from .ha_host import HomeAssistantHost
            from .native import conflicting_controller

            enable = self._data.get("control_enable")
            if enable and (
                not self._control_enable_valid(enable)
                or (state := self.hass.states.get(enable)) is None
                or state.state != "on"
            ):
                errors["base"] = "control_enable_off"
            self._conflict = conflicting_controller(
                HomeAssistantHost(self.hass, self._existing), climates
            )
            if self._conflict is not None:
                errors["base"] = "native_controller_conflict"
        return errors

    async def async_step_control_mode(self, user_input=None) -> FlowResult:
        """Switch the whole installation without revisiting any room forms."""
        if not self._existing or not self._quick_control or not self._units:
            return self.async_abort(reason="no_units")
        errors = {}
        if user_input is not None:
            mode = user_input.get("mode")
            enable = user_input.get("control_enable")
            self._data.pop("control_enable", None)
            if enable is not None:
                self._data["control_enable"] = enable
            # An offline planner or an unavailable device must never trap an
            # installation in native mode. Revoke all start permissions here.
            if (
                mode == "shadow"
                and self._existing.data.get("native_control")
                and user_input.get("confirm_mode_change") is True
                and not self._existing.data.get("controller_status")
            ):
                return self.async_update_reload_and_abort(
                    self._existing,
                    data={
                        **self._data,
                        "native_control": False,
                        "shadow_control": True,
                        "automatic_heat": [],
                        "automatic_selection": [],
                    },
                )
            if enable is not None and not self._control_enable_valid(enable):
                errors["control_enable"] = "invalid_control_enable"
            if mode not in ("native", "shadow"):
                errors["mode"] = "invalid_control_mode"
            if user_input.get("confirm_mode_change") is not True:
                errors["confirm_mode_change"] = "mode_confirmation_required"
            climates = [unit["climate"] for unit in self._units]
            if (
                len(set(climates)) != len(climates)
                or set(climates) & self._used_climates()
            ):
                errors["base"] = "duplicate_climate"
            if not errors:
                self._data.update(
                    native_control=mode == "native",
                    shadow_control=mode == "shadow",
                )
                if mode == "native":
                    return await self.async_step_native_start()
                _revoke_starts(self._data)
                if self._existing.data.get("controller_status"):
                    return await self.async_step_control_release_confirm()
                return self._async_finish()
        return self.async_show_form(
            step_id="control_mode",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required("mode"): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=["shadow", "native"],
                                translation_key="control_mode",
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        ),
                        vol.Optional("control_enable"): selector.EntitySelector(
                            selector.EntitySelectorConfig(
                                domain=["input_boolean", "binary_sensor"]
                            )
                        ),
                        vol.Required(
                            "confirm_mode_change", default=False
                        ): selector.BooleanSelector(),
                    }
                ),
                user_input
                if user_input is not None
                else {
                    "mode": "native"
                    if native_enabled(self._existing.data)
                    else "shadow",
                    **(
                        {"control_enable": self._data["control_enable"]}
                        if self._data.get("control_enable")
                        else {}
                    ),
                },
            ),
            errors=errors,
        )

    async def async_step_native_start(self, user_input=None) -> FlowResult:
        """Only offer start permissions after an explicit Native choice."""
        if (
            not self._existing
            or not self._quick_control
            or not self._data.get("native_control")
        ):
            return self.async_abort(reason="native_not_requested")
        choices = await self._automatic_heat_choices()
        errors = {}
        if user_input is not None:
            devices = user_input.get("automatic_devices", [])
            start = user_input.get("allow_start") is True
            stop = user_input.get("allow_stop") is True
            if (
                not isinstance(devices, list)
                or any(
                    not isinstance(entity, str) or entity not in choices
                    for entity in devices
                )
                or len(devices) != len(set(devices))
            ):
                errors["automatic_devices"] = "invalid_automatic_heat"
            elif devices and stop and not start:
                # A unit switched off without restart permission may leave a
                # room cold until someone notices.
                errors["allow_stop"] = "stop_requires_start"
            else:
                automatic = devices if start else []
                stopping = devices if stop else []
                if getattr(self, "_start_prefill", None) == (devices, start, stop):
                    # An unchanged form keeps per-device permissions from
                    # earlier versions instead of widening or dropping them.
                    automatic = [
                        e for e in self._data.get("automatic_heat", []) if e in devices
                    ]
                    stopping = [
                        e
                        for e in self._data.get("automatic_selection", [])
                        if e in automatic
                    ]
                self._data["automatic_heat"] = automatic
                self._data["automatic_selection"] = stopping
                try:
                    if automatic:
                        await check_backend(
                            self.hass, self._data["url"], require_heat_start=True
                        )
                    else:
                        await check_backend(self.hass, self._data["url"])
                except BackendError:
                    errors["base"] = (
                        "heat_start_not_supported" if automatic else "cannot_connect"
                    )
                else:
                    return await self.async_step_native_confirm()
        starts = self._data.get("automatic_heat", [])
        stops = self._data.get("automatic_selection", [])
        starts = starts if isinstance(starts, list) else []
        stops = stops if isinstance(stops, list) else []
        devices = [entity for entity in choices if entity in starts or entity in stops]
        # Tick an action only when every listed device already has it, so an
        # unchanged submit never grants more than before.
        prefill = (
            devices,
            not devices or set(devices) <= set(starts),
            not devices or set(devices) <= set(stops),
        )
        if user_input is None:
            self._start_prefill = prefill
        return self.async_show_form(
            step_id="native_start",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Optional("automatic_devices"): selector.EntitySelector(
                            selector.EntitySelectorConfig(
                                domain="climate",
                                multiple=True,
                                include_entities=choices,
                            )
                        ),
                        vol.Optional(
                            "allow_start", default=True
                        ): selector.BooleanSelector(),
                        vol.Optional(
                            "allow_stop", default=True
                        ): selector.BooleanSelector(),
                    }
                ),
                user_input
                if user_input is not None
                else {
                    "automatic_devices": prefill[0],
                    "allow_start": prefill[1],
                    "allow_stop": prefill[2],
                },
            ),
            errors=errors,
        )

    def _offline_quiet(self, unit):
        """Defer validation only for an existing device's unchanged quiet control."""
        if not self._existing or unit.get("quiet_control", {}).get("kind") not in (
            *quiet.ATTR,
            "switch",
        ):
            return False
        state = self.hass.states.get(unit["climate"])
        if state and state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return False
        return any(
            old["climate"] == unit["climate"]
            and old.get("quiet_control") == unit["quiet_control"]
            for old in self._existing.data["units"]
        )

    def _retain_offline_profile(self, unit):
        """Do not enable control or accept a new grid while a head is offline."""
        if not self._offline_quiet(unit):
            return False
        previous = self._existing.data
        return all(
            not self._data.get(key) or previous.get(key)
            for key in ("native_control", "shadow_control")
        ) and any(
            old["climate"] == unit["climate"]
            and old.get("step_override_c") == unit.get("step_override_c")
            and old.get("temperature") == unit.get("temperature")
            for old in previous["units"]
        )

    async def async_step_room(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Configure the next indoor unit, keeping optional suggestions clearable."""
        if not self._climates:
            return await self.async_step_user()
        template = self._templates[self._room_index]
        climate = template["climate"]
        retained = "min_c" in template
        errors: dict[str, str] = {}
        if user_input is not None and retained and user_input.get("remove", False):
            if self._room_index == len(self._templates) - 1 and not self._units:
                errors["base"] = "no_units"
                user_input = None
            else:
                self._room_index += 1
                return await self._async_advance()
        if user_input is not None:
            if self._existing:
                climate = user_input.get("climate", climate)
                if not self._known_climate(climate):
                    errors["climate"] = "invalid_climate"
                elif climate in self._used_climates() or any(
                    unit["climate"] == climate for unit in self._units
                ):
                    errors["climate"] = "duplicate_climate"
            temperature = user_input.get("temperature")
            humidity = user_input.get("humidity")
            if not self._is_sensor(humidity, "humidity") or (
                humidity and humidity == self._data.get("outdoor_humidity")
            ):
                errors["humidity"] = "invalid_sensor"
            if not self._is_sensor(temperature, "temperature") or (
                temperature and temperature == self._data["outdoor_temperature"]
            ):
                errors["temperature"] = "invalid_sensor"
            min_c = float(user_input.get("min_c", template.get("min_c", math.nan)))
            max_c = float(user_input.get("max_c", template.get("max_c", math.nan)))
            if not math.isfinite(min_c) or not math.isfinite(max_c) or min_c >= max_c:
                errors["min_c"] = "invalid_range"
            # Missing input preserves an existing override. Explicit Auto clears it.
            override = user_input.get(
                "step_override_c",
                "1.0" if template.get("step_override_c") == 1.0 else "auto",
            )
            unit = {
                **template,
                "climate": climate,
                "temperature": temperature,
                "min_c": min_c,
                "max_c": max_c,
            }
            previous_control = unit.pop("quiet_control", {})
            kind = user_input.get("quiet_kind", previous_control.get("kind", "none"))
            if kind != "none":
                field = "entity" if kind == "switch" else "label"
                value = user_input.get("quiet_" + field, previous_control.get(field))
                control = {"kind": kind, field: value}
                unit["quiet_control"] = control
                if (
                    not self._offline_quiet(unit)
                    and not quiet.valid(self.hass.states.get, climate, control)
                ) or (
                    kind == "switch"
                    and any(
                        other.get("quiet_control") == control for other in self._units
                    )
                ):
                    errors["quiet_" + field] = "invalid_quiet"
            # A local ventilator belongs to one probe, even with multiple heads.
            taken = {self._data.get(key) for key in _OBSERVATION_INPUTS}
            taken.update((temperature, self._data.get("outdoor_temperature")))
            for other in self._units:
                taken.update(other.get(key) for key in _LOCAL_AIR)
            for key, kind in _LOCAL_AIR.items():
                unit.pop(key, None)
                source = user_input.get(key)
                if not source:
                    continue
                if not temperature or not self._is_sensor(source, kind):
                    errors[key] = "invalid_sensor"
                elif source in taken or any(
                    other.get("temperature") == temperature
                    and any(other.get(field) for field in _LOCAL_AIR)
                    for other in self._units
                ):
                    errors[key] = "duplicate_observation"
                else:
                    unit[key] = source
                    taken.add(source)
            unit.pop("fan_feedback", None)
            if feedback := user_input.get("fan_feedback"):
                # One feedback per unit, and no room sensor of any unit.
                claimed = taken | {humidity}
                for other in self._units:
                    claimed.update(
                        (other.get("temperature"), other.get("fan_feedback"))
                    )
                if self._fan_feedback_valid(feedback, claimed):
                    unit["fan_feedback"] = feedback
                else:
                    errors["fan_feedback"] = "invalid_fan_feedback"
            unit.pop("activity", None)
            if presence := user_input.get("activity"):
                if all(self._is_presence(entity) for entity in presence):
                    unit["activity"] = list(dict.fromkeys(presence))
                else:
                    errors["activity"] = "invalid_activity"
            unit.pop("step_override_c", None)
            if humidity:
                unit["humidity"] = humidity
            else:
                unit.pop("humidity", None)
            if override == "1.0":
                unit["step_override_c"] = 1.0
            elif override != "auto":
                errors["step_override_c"] = "invalid_step_override"
            if self._data.get("native_control", False):
                errors.update(self._native_unit_errors(unit))
            if self._data.get("native_control") or self._data.get("shadow_control"):
                if not self._valid_control_grid(unit):
                    errors["step_override_c"] = "invalid_control_grid"
            if not self._existing and set(self._climates) & self._used_climates():
                return self.async_abort(reason="duplicate_climate")
            if not errors:
                self._units.append(unit)
                self._room_index += 1
                return await self._async_advance()

        schema = vol.Schema(
            {
                vol.Optional("quiet_kind"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["none", "switch", "preset", "fan_mode"],
                        translation_key="quiet_kind",
                    )
                ),
                vol.Optional("quiet_entity"): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=list(quiet.DOMAINS))
                ),
                vol.Optional("quiet_label"): selector.TextSelector(),
                vol.Optional("temperature"): _sensor_selector("temperature"),
                vol.Optional("humidity"): _sensor_selector("humidity"),
                **{
                    vol.Optional(key): _sensor_selector(kind)
                    for key, kind in _LOCAL_AIR.items()
                },
                # Any sensor: numeric (vibration, rpm, %) or text (speed names).
                vol.Optional("fan_feedback"): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
                vol.Optional("activity"): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="binary_sensor",
                        device_class=["occupancy", "motion", "presence"],
                        multiple=True,
                    )
                ),
                vol.Optional("step_override_c"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["auto", "1.0"],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        translation_key="control_step",
                    )
                ),
                (
                    vol.Optional("min_c") if retained else vol.Required("min_c")
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        mode=selector.NumberSelectorMode.BOX,
                        step="any",
                        unit_of_measurement="°C",
                    )
                ),
                (
                    vol.Optional("max_c") if retained else vol.Required("max_c")
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        mode=selector.NumberSelectorMode.BOX,
                        step="any",
                        unit_of_measurement="°C",
                    )
                ),
            }
        )
        if self._existing:
            schema = schema.extend(
                {
                    vol.Optional("climate"): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="climate")
                    )
                }
            )
        if retained:
            schema = schema.extend(
                {vol.Optional("remove", default=False): selector.BooleanSelector()}
            )
        suggestions = user_input
        if suggestions is None:
            suggestions = {}
            if retained:
                previous = template
                suggestions = {
                    key: value for key, value in previous.items() if value is not None
                }
            elif (temperature := self._suggest_temperature(climate)) is not None:
                suggestions["temperature"] = temperature
            saved = suggestions.pop("quiet_control", {})
            control = saved or quiet.suggest(self.hass, climate)
            # Retained rooms must opt in even if HA submits every suggestion.
            suggestions["quiet_kind"] = (saved if retained else control).get(
                "kind", "none"
            )
            for key in ("entity", "label"):
                if key in control:
                    suggestions["quiet_" + key] = control[key]
            suggestions["step_override_c"] = (
                "1.0" if template.get("step_override_c") == 1.0 else "auto"
            )
        state = self.hass.states.get(climate)
        return self.async_show_form(
            step_id="room",
            data_schema=self.add_suggested_values_to_schema(schema, suggestions),
            errors=errors,
            description_placeholders={
                "climate": state.name if state is not None else climate,
                "entity_id": climate,
                "quiet_warning": f"⚠ {climate} offline. "
                if self._offline_quiet(template)
                else "",
                "current": str(self._room_index + 1),
                "total": str(len(self._climates)),
            },
        )

    async def _async_advance(self) -> FlowResult:
        """Commit once, after all rooms and a final cross-entry duplicate check."""
        if self._room_index < len(self._templates):
            return await self.async_step_room()
        if not self._data.get("native_control"):
            _revoke_starts(self._data)
        elif "automatic_heat" in self._data:
            climates = {unit["climate"] for unit in self._units}
            self._data["automatic_heat"] = [
                entity for entity in self._data["automatic_heat"] if entity in climates
            ]
        if any(unit["climate"] in self._used_climates() for unit in self._units):
            return self.async_abort(reason="duplicate_climate")
        if self._data.get("native_control", False):
            return await self.async_step_native_confirm()
        if self._existing and self._existing.data.get("controller_status"):
            return await self.async_step_control_release_confirm()
        return self._async_finish()

    async def async_step_control_release_confirm(self, user_input=None) -> FlowResult:
        """Removing a retired controller veto must itself be explicitly approved."""
        if (
            not self._existing
            or not self._existing.data.get("controller_status")
            or not self._units
        ):
            return self.async_abort(reason="control_release_required")
        errors = {}
        if user_input is not None:
            errors.update(await self._control_preflight())
            if user_input.get("confirm_other_controllers_disabled") is True:
                if not errors:
                    self._control_release_confirmed = True
                    return self._async_finish()
            else:
                errors["confirm_other_controllers_disabled"] = (
                    "native_confirmation_required"
                )
        return self.async_show_form(
            step_id="control_release_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "confirm_other_controllers_disabled"
                    ): selector.BooleanSelector()
                }
            ),
            errors=errors,
        )

    def _valid_control_grid(self, unit: dict[str, Any]) -> bool:
        """Use a Celsius grid anchored at the device minimum, like the backend."""
        if self._retain_offline_profile(unit):
            return True
        climate = self.hass.states.get(unit["climate"])
        if climate is None:
            return False
        attrs = climate.attributes
        low, high = attrs.get("min_temp"), attrs.get("max_temp")
        reported_step = attrs.get("target_temp_step")
        if (
            any(
                type(value) not in (int, float) or not math.isfinite(value)
                for value in (low, high, reported_step)
            )
            or reported_step <= 0
        ):
            return False
        scale = self.hass.config.units.temperature_unit
        low = TemperatureConverter.convert(low, scale, UnitOfTemperature.CELSIUS)
        high = TemperatureConverter.convert(high, scale, UnitOfTemperature.CELSIUS)
        reported_step = (
            reported_step / 1.8
            if scale == UnitOfTemperature.FAHRENHEIT
            else reported_step
        )
        step = unit.get("step_override_c", reported_step)
        # An override may coarsen a valid profile, not invent missing device data.
        if reported_step not in (0.5, 1) or step not in (0.5, 1):
            return False
        return high - low >= step and low % step == 0

    def _native_unit_errors(self, unit: dict[str, Any]) -> dict[str, str]:
        """Require usable external Celsius readings and a supported device profile."""
        errors: dict[str, str] = {}
        low, high = unit["min_c"], unit["max_c"]
        if not (16 <= low < high <= 28):
            errors["min_c"] = "native_comfort_range"
        temperature = unit.get("temperature")
        source = self.hass.states.get(temperature) if temperature else None
        if (
            not self._is_sensor(temperature, "temperature")
            or temperature == self._data.get("outdoor_temperature")
            or source is None
            or source.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
            or source.attributes.get("unit_of_measurement") != UnitOfTemperature.CELSIUS
        ):
            errors["temperature"] = "native_external_temperature"
        else:
            try:
                if not math.isfinite(float(source.state)):
                    errors["temperature"] = "native_external_temperature"
            except (ValueError, OverflowError):
                errors["temperature"] = "native_external_temperature"

        if self._retain_offline_profile(unit):
            return errors
        climate = self.hass.states.get(unit["climate"])
        attrs = climate.attributes if climate else {}
        features = attrs.get("supported_features")
        device_low, device_high = attrs.get("min_temp"), attrs.get("max_temp")
        step = unit.get("step_override_c", attrs.get("target_temp_step"))
        if (
            climate is None
            or climate.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
            or self.hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS
            or attrs.get("temperature_unit", UnitOfTemperature.CELSIUS)
            != UnitOfTemperature.CELSIUS
            or not isinstance(features, int)
            or isinstance(features, bool)
            or not features & ClimateEntityFeature.TARGET_TEMPERATURE
            or type(step) not in (int, float)
            or step not in (0.5, 1)
            or type(device_low) not in (int, float)
            or type(device_high) not in (int, float)
            or not math.isfinite(device_low)
            or not math.isfinite(device_high)
            or device_low >= device_high
        ):
            errors["climate"] = "native_device_profile"
        return errors

    async def async_step_native_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Never persist native control without an explicit final confirmation."""
        if (
            not self._existing
            or not self._data.get("native_control")
            or not self._units
        ):
            return self.async_abort(reason="native_not_requested")
        climates = [unit["climate"] for unit in self._units]
        if len(climates) != len(set(climates)) or set(climates) & self._used_climates():
            return self.async_abort(reason="duplicate_climate")
        errors: dict[str, str] = await self._control_preflight()
        if self.hass.config.units.temperature_unit != UnitOfTemperature.CELSIUS:
            errors["base"] = "native_celsius_required"
        else:
            # Recheck live attributes on every visit, including the final submit.
            for unit in self._units:
                if unit_errors := self._native_unit_errors(unit):
                    errors["base"] = next(iter(unit_errors.values()))
                    break
        starts = self._data.get("automatic_heat", [])
        stops = [
            entity
            for entity in self._data.get("automatic_selection", [])
            if entity in starts
        ]
        if user_input is not None:
            if user_input.get("confirm_other_controllers_disabled") is not True:
                errors["confirm_other_controllers_disabled"] = (
                    "native_confirmation_required"
                )
            if not errors:
                self._control_release_confirmed = True
                self._data["automatic_selection"] = stops
                return self._async_finish()
        return self.async_show_form(
            step_id="native_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "confirm_other_controllers_disabled"
                    ): selector.BooleanSelector()
                }
            ),
            errors=errors,
            description_placeholders={
                "climates": ", ".join(climates),
                "controller": getattr(self, "_conflict", None) or "",
                "starts": ", ".join(starts) or "—",
                "stops": ", ".join(stops) or "—",
                "enable": self._data.get("control_enable") or "—",
            },
        )

    def _async_finish(self) -> FlowResult:
        """Persist once; setup itself never sends device commands."""
        if (
            self._existing
            and self._existing.data.get("controller_status")
            and not self._control_release_confirmed
        ):
            return self.async_abort(reason="control_release_required")
        if self._data.get("shadow_control") and self._data.get("native_control"):
            return self.async_abort(reason="shadow_controller_conflict")
        if self._data.get("native_control") or self._data.get("shadow_control"):
            if any(not self._valid_control_grid(unit) for unit in self._units):
                return self.async_abort(reason="invalid_control_grid")
        if self._data.get("native_control") and any(
            u.get("quiet_control")
            and not self._offline_quiet(u)
            and not quiet.valid(self.hass.states.get, u["climate"], u["quiet_control"])
            for u in self._units
        ):
            return self.async_abort(reason="invalid_quiet")
        data = {**self._data, "units": self._units}
        if "automatic_heat" in data:
            climates = {unit["climate"] for unit in self._units}
            data["automatic_heat"] = [
                entity for entity in data["automatic_heat"] if entity in climates
            ]
        if "automatic_selection" in data:
            data["automatic_selection"] = [
                entity
                for entity in data["automatic_selection"]
                if data.get("native_control")
                and entity in data.get("automatic_heat", [])
            ]
        if self._existing:
            return self.async_update_reload_and_abort(
                self._existing, title=self._data["name"], data=data
            )
        return self.async_create_entry(title=self._data["name"], data=data)
