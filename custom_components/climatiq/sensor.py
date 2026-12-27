"""Read-only room and plant sensors for ClimatIQ."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import (
    MATCH_ALL,
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN, quiet
from .actions import history
from .comfort import load_records, suggestion
from .comfort_metrics import ComfortMetrics
from .coordinator import VENTILATION_INPUTS
from .core.response_score import CATEGORIES
from .performance import PlantMetric, plant_metrics

REFERENCE_VALUES = (
    (
        "reference_energy_7d",
        "reference_kwh",
        UnitOfEnergy.KILO_WATT_HOUR,
        SensorDeviceClass.ENERGY,
    ),
    (
        "reference_savings_7d",
        "savings_kwh",
        UnitOfEnergy.KILO_WATT_HOUR,
        SensorDeviceClass.ENERGY,
    ),
    ("reference_savings_percent_7d", "savings_pct", PERCENTAGE, None),
    ("reference_savings_cost_7d", "savings_eur", "EUR", SensorDeviceClass.MONETARY),
)


async def async_setup_entry(hass, entry, async_add_entities):
    sensors = [
        ComfortSensor(entry.runtime_data, index, unit)
        for index, unit in enumerate(entry.data["units"])
    ]
    sensors.extend(await plant_metrics(hass, entry))
    if entry.runtime_data.estimator is not None:
        sensors.append(PlantActivity(entry.runtime_data))
    if any(entry.data.get(role) for role in VENTILATION_INPUTS):
        sensors.append(VentilationInputs(entry.runtime_data))
    if entry.runtime_data.planning.configured:
        sensors.append(EnergyOutlook(entry.runtime_data))
    if entry.data.get("mpc_control"):
        sensors.append(ConsumptionForecast(entry.runtime_data))
    if entry.runtime_data.native:
        metrics = ComfortMetrics(entry.runtime_data)
        await metrics.async_start()
        sensors.extend(
            ZoneMetric(metrics, metric, probe)
            for probe in (None, *metrics.zones)
            for metric in ("comfort_24h", "building_model_60m")
        )
    coordinator = entry.runtime_data
    if coordinator.native:
        sensors.append(ForecastError(coordinator, "recovery"))
        if coordinator.native.mpc:
            sensors.extend(ForecastError(coordinator, kind) for kind in CATEGORIES)
    if (
        coordinator.native
        and coordinator.native.mpc
        and entry.data.get("energy_sensor")
    ):
        sensors.append(ReferenceStatus(coordinator))
        sensors.extend(
            ReferenceValue(coordinator, metric, field, unit, device_class)
            for metric, field, unit, device_class in REFERENCE_VALUES
        )
    current = {sensor.unique_id for sensor in sensors}
    registry = er.async_get(hass)
    for existing in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            existing.platform == DOMAIN
            and existing.unique_id.startswith(
                (
                    f"{entry.entry_id}_comfort_",
                    f"{entry.entry_id}_metric_",
                    f"{entry.entry_id}_monitor_",
                )
            )
            and existing.unique_id not in current
        ):
            registry.async_remove(existing.entity_id)
    async_add_entities(sensors)


class ForecastError(CoordinatorEntity, PlantMetric):
    """Mean absolute error for comparable observations of one event type."""

    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator, kind):
        CoordinatorEntity.__init__(self, coordinator)
        PlantMetric.__init__(self, coordinator.config_entry, f"forecast_{kind}")
        self.kind = kind
        # A temperature difference must not undergo an absolute °F conversion.
        self._attr_native_unit_of_measurement = {
            "energy": UnitOfEnergy.KILO_WATT_HOUR,
            "recovery": "min",
        }.get(kind, "K")
        self._attr_suggested_display_precision = {"energy": 4, "recovery": 1}.get(
            kind, 3
        )

    @property
    def _report(self):
        if self.kind == "recovery":
            return self.coordinator.habitat.recovery_metrics
        return self.coordinator.native.mpc.response_metrics.get(self.kind, {})

    @property
    def native_value(self):
        return self._report.get("mae")

    @property
    def extra_state_attributes(self):
        return self._attr_extra_state_attributes | {
            "horizon_minutes": None if self.kind == "recovery" else 15,
            "samples": 0,
            **self._report,
        }


class ReferenceStatus(CoordinatorEntity, PlantMetric):
    """Expose the rolling reference report and the current sampling status."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "no_data",
        "no_support",
        "low_coverage",
        "poor_fit",
        "unequal_comfort",
        "uncertain",
        "comparable",
    ]
    # Keep changing report details in live state and the status itself in history.
    _unrecorded_attributes = frozenset({MATCH_ALL})

    def __init__(self, coordinator):
        CoordinatorEntity.__init__(self, coordinator)
        PlantMetric.__init__(self, coordinator.config_entry, "reference_status")

    @property
    def native_value(self):
        return self.coordinator.reference.data.get("status", "no_data")

    @property
    def extra_state_attributes(self):
        return self._attr_extra_state_attributes | self.coordinator.reference.data


class ReferenceValue(CoordinatorEntity, PlantMetric):
    """Publish a rolling total or difference from the virtual reference."""

    def __init__(self, coordinator, metric, field, unit, device_class):
        CoordinatorEntity.__init__(self, coordinator)
        PlantMetric.__init__(self, coordinator.config_entry, metric)
        self._field = field
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class

    @property
    def native_value(self):
        return self.coordinator.reference.data.get(self._field)


class ZoneMetric(CoordinatorEntity, SensorEntity):
    """Publish the result at plant or distinct temperature-probe scope."""

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset(
        {"home", "away", "coverage_pct", "mae_c", "persistence_mae_c", "samples"}
    )

    def __init__(self, coordinator, metric, probe):
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self.metric = metric
        self.probe = probe
        self._attr_translation_key = metric if probe is None else f"zone_{metric}"
        self._attr_unique_id = f"{entry.entry_id}_metric_{metric}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self._attr_native_unit_of_measurement = (
            PERCENTAGE if metric == "comfort_24h" else UnitOfTemperature.KELVIN
        )
        self._attr_icon = (
            "mdi:home-thermometer-outline"
            if metric == "comfort_24h"
            else "mdi:chart-line"
        )
        self._scope = {"scope": "plant", "zone_count": len(coordinator.zones)}
        if probe is not None:
            self._attr_unique_id += f"_{probe}"
            state = coordinator.hass.states.get(probe)
            self._attr_translation_placeholders = {
                "zone": state.name if state else probe
            }
            self._scope = {
                "scope": "zone",
                "zone_probe": probe,
                "climate_entities": [
                    entry.data["units"][i]["climate"] for i in coordinator.zones[probe]
                ],
            }

    @property
    def result(self):
        return self.coordinator.data[self.probe][self.metric]

    @property
    def native_value(self):
        if self.metric == "comfort_24h":
            return self.result["home"]["within_pct"]
        return self.result["mae_c"]

    @property
    def extra_state_attributes(self):
        return {
            "climatiq_plant": self.coordinator.config_entry.entry_id,
            "climatiq_metric": self.metric,
            **self._scope,
            **self.result,
        }


class VentilationInputs(CoordinatorEntity, SensorEntity):
    """Show which ventilation measurements can enter the local forecasts."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_options = ["complete", "partial", "no_data"]
    _attr_translation_key = "ventilation_inputs"
    _attr_has_entity_name = True
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_monitor_ventilation_inputs"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self.sources = {
            role: entry.data[role]
            for role in VENTILATION_INPUTS
            if entry.data.get(role)
        }

    @property
    def native_value(self):
        statuses = self.coordinator.ventilation.get("source_status", {})
        fresh = sum(status == "fresh" for status in statuses.values())
        if fresh == len(VENTILATION_INPUTS):
            return "complete"
        return "partial" if fresh else "no_data"

    @property
    def extra_state_attributes(self):
        return {
            "climatiq_plant": self.coordinator.config_entry.entry_id,
            "climatiq_metric": "ventilation_inputs",
            "sources": self.sources,
            **(self.coordinator.ventilation if self.available else {}),
        }


class EnergyOutlook(CoordinatorEntity, SensorEntity):
    """Report one compact set of price and weather observations per system."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["ready", "partial", "unavailable"]
    _attr_translation_key = "energy_outlook"
    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_monitor_energy_outlook"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def native_value(self):
        return self.coordinator.planning.summary.get("status", "unavailable")

    @property
    def extra_state_attributes(self):
        return {
            "climatiq_plant": self.coordinator.config_entry.entry_id,
            "climatiq_metric": "energy_outlook",
            **{
                k: v
                for k, v in self.coordinator.planning.summary.items()
                if k != "status"
            },
        }


class ConsumptionForecast(CoordinatorEntity, SensorEntity):
    """Expected electrical demand of the complete outdoor system."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_translation_key = "consumption_forecast"
    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset({"generated_at", "start", "power_w", "sources"})

    def __init__(self, coordinator):
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_monitor_consumption_forecast"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})

    @property
    def available(self):
        return super().available and bool(self.coordinator.mpc_forecast.get("power_w"))

    @property
    def native_value(self):
        curve = self.coordinator.mpc_forecast.get("power_w")
        return curve[0] if curve else None

    @property
    def extra_state_attributes(self):
        return {
            "climatiq_plant": self.coordinator.config_entry.entry_id,
            "climatiq_metric": "consumption_forecast",
            **(self.coordinator.mpc_forecast if self.available else {}),
        }


class PlantActivity(CoordinatorEntity, SensorEntity):
    """Keep estimated activity separate from measured runtime counters."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["running", "idle", "uncertain"]
    _attr_translation_key = "plant_activity"
    _attr_has_entity_name = True
    _attr_icon = "mdi:heat-pump-outline"

    def __init__(self, coordinator):
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_monitor_plant_activity"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})

    @property
    def native_value(self):
        return self.coordinator.activity.get("compressor_state", "uncertain")

    @property
    def extra_state_attributes(self):
        return {
            "climatiq_plant": self.coordinator.config_entry.entry_id,
            "climatiq_metric": "plant_activity",
            **(self.coordinator.activity if self.available else {}),
        }


class ComfortSensor(CoordinatorEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["below", "within", "above", "unknown"]
    _attr_translation_key = "comfort"
    _unrecorded_attributes = frozenset({"mpc_plan", "building_model", "occupancy_plan"})
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator, index, unit):
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._index = index
        self.unit = unit
        self.climate = unit["climate"]
        self.comfort_records = []
        self.comfort_storage_valid = True
        self._attr_unique_id = f"{entry.entry_id}_comfort_{unit.get('slot', index)}"
        self._attr_name = f"ClimatIQ {unit['climate'].split('.')[1]} comfort"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="ClimatIQ",
            model="Single-Split" if len(entry.data["units"]) == 1 else "Multi-Split",
        )

    @property
    def native_room_c(self):
        return self.coordinator.data[self._index]["room_c"] if self.available else None

    @property
    def automation(self):
        if self.coordinator.config_entry.data.get("controller_status"):
            return "blocked", None
        if self.coordinator.native:
            return self.coordinator.native.status(self.climate)
        return "disconnected", None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.hass.data[DOMAIN].add(self)
        async with self.coordinator.feedback_lock:
            try:
                self.comfort_records = await load_records(
                    history(self.hass, self.coordinator.config_entry.entry_id)
                )
            except (HomeAssistantError, OSError, ValueError):
                self.comfort_storage_valid = False

    async def async_will_remove_from_hass(self):
        self.hass.data[DOMAIN].discard(self)
        async with self.coordinator.feedback_lock:
            await super().async_will_remove_from_hass()

    @property
    def native_value(self):
        return self.coordinator.data[self._index]["comfort"]

    def comfort_preference(self):
        low, high = self.unit["min_c"], self.unit["max_c"]
        learning = suggestion(
            self.comfort_records if self.comfort_storage_valid else [],
            self.climate,
            low,
            high,
            active=bool(self.coordinator.native),
        )
        if not self.comfort_storage_valid:
            learning.update(
                status="storage_error", suggested_target_c=None, shift_c=None
            )
        return learning

    @property
    def extra_state_attributes(self):
        result = self.coordinator.data[self._index].copy()
        result.pop("comfort")
        control = self.unit.get("quiet_control", {"kind": "none"})
        current = quiet.read(self.coordinator.hass.states.get, self.unit)
        info = result.get("fan_decision", {})
        decision = None
        if control["kind"] != "none" and "quiet" in info:
            decision = "quiet_on" if info["quiet"] else "quiet_off"
        result["quiet_control"] = {
            **control,
            "state": current,
            "last_decision": decision,
        }
        if self.coordinator.native:
            if self.climate in self.coordinator.config_entry.data.get(
                "automatic_heat", []
            ):
                result["automatic_heat"] = True
            native = self.coordinator.native
            if control["kind"] != "none":
                echo = native.data.get("fan_readback", {}).get(self.climate, {})
                pending = native.data.get("pending") or {}
                if pending.get("entity") == self.climate and "quiet" in pending.get(
                    "fan", {}
                ):
                    decision = "requested_" + pending["fan"]["action"]
                elif echo.get("action") in ("quiet_on", "quiet_off"):
                    decision = echo["action"] + "_" + echo["result"]
                result["quiet_control"]["last_decision"] = decision
                if info:
                    result["fan_decision"] = {
                        **info,
                        "quiet": current,
                        "readback": echo or None,
                    }
            if self.climate in self.coordinator.config_entry.data.get(
                "automatic_selection", []
            ):
                result["automatic_selection"] = True
                result["auto_stopped_at"] = native.data.get("auto_stopped", {}).get(
                    self.climate
                )
                result["selection_proposal"] = native.selection.diagnostics.get(
                    self.climate
                )
            if self.coordinator.native.data.get("held", {}).get(self.climate):
                result["resume_required"] = True
            result["last_readback"] = self.coordinator.native.data.get(
                "readback", {}
            ).get(self.climate)
        state, until = self.automation
        if self.coordinator.native and self.coordinator.native.unverified_device(
            self.climate
        ):
            result["automation_reason"] = "unverified_device"
        elif result.get("automation_reason") == "unverified_device":
            result.pop("automation_reason")
        learning = self.comfort_preference()
        if self.coordinator.native and self.coordinator.native.heat_requested(
            self.climate
        ):
            result["heat_request"] = "pending"
        last = next(
            (
                item
                for item in reversed(self.comfort_records)
                if item.get("climate") == self.climate
            ),
            {},
        )
        return {
            **result,
            "climate_entity": self.climate,
            "temperature_entity": self.unit["temperature"],
            **(
                {"control_requires_confirmation": True}
                if self.coordinator.config_entry.data.get("controller_status")
                else {}
            ),
            **({"native_control": True} if self.coordinator.native else {}),
            "automation_state": state,
            "pause_until": until,
            "system_name": self.coordinator.config_entry.title,
            "climatiq_system": self.coordinator.config_entry.entry_id,
            "comfort_learning": learning,
            "comfort_feedback_last_id": last.get("id"),
        }
