"""Read-only comfort assessment for each configured indoor unit."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from datetime import timedelta
from collections.abc import Mapping
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import DOMAIN
from .actions import automation, history
from .comfort import load_records, suggestion
from .performance import plant_metrics
from .coordinator import VENTILATION_INPUTS
from homeassistant.const import EntityCategory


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
    _attr_icon = "mdi:home-thermometer-outline"

    def __init__(self, coordinator, index, unit):
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._index = index
        self.unit = unit
        self.climate = unit["climate"]
        self.status_id = (
            None if coordinator.shadow else entry.data.get("controller_status")
        )
        self.request = self.confirmation = None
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
        if self.coordinator.native:
            return self.coordinator.native.status(self.climate)
        status = self.hass.states.get(self.status_id) if self.status_id else None
        return automation(status, self.entity_id, self.climate)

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
        if self.status_id:
            self.async_on_remove(
                async_track_state_change_event(self.hass, self.status_id, self._changed)
            )
            self.async_on_remove(
                async_track_time_interval(
                    self.hass, self._refresh_status, timedelta(seconds=30)
                )
            )

    @callback
    def _refresh_status(self, now):
        self.async_write_ha_state()

    @callback
    def _changed(self, event):
        state = event.data["new_state"]
        ack = state.attributes.get("climatiq_ack") if state else None
        if (
            self.request
            and not self.confirmation.done()
            and isinstance(ack, Mapping)
            and ack.get("id") == self.request["id"]
        ):
            accepted = ack.get("accepted")
            self.confirmation.set_result(accepted is True or accepted == "true")
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self):
        self.hass.data[DOMAIN].discard(self)
        if self.confirmation and not self.confirmation.done():
            self.confirmation.set_result(False)
        async with self.coordinator.feedback_lock:
            await super().async_will_remove_from_hass()

    @property
    def native_value(self):
        return self.coordinator.data[self._index]["comfort"]

    @property
    def extra_state_attributes(self):
        result = self.coordinator.data[self._index].copy()
        result.pop("comfort")
        if self.coordinator.native:
            result["last_readback"] = self.coordinator.native.data.get(
                "readback", {}
            ).get(self.climate)
        state, until = self.automation
        learning = suggestion(
            self.comfort_records, self.climate, self.unit["min_c"], self.unit["max_c"]
        )
        if not self.comfort_storage_valid:
            learning.update(
                status="storage_error",
                suggested_target_c=None,
                shift_c=None,
            )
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
            **({"native_control": True} if self.coordinator.native else {}),
            "automation_state": state,
            "pause_until": until,
            **({"climatiq_resume": self.request} if self.request else {}),
            "system_name": self.coordinator.config_entry.title,
            "climatiq_system": self.coordinator.config_entry.entry_id,
            "comfort_learning": learning,
            "comfort_feedback_last_id": last.get("id"),
        }
