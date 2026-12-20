"""Absence limits and the floor area served by this system."""

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import DOMAIN
from .trip import TripEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [
            TripFloor(entry, "floor_c"),
            TripRecovery(entry, "max_recovery_minutes"),
            HeatedArea(entry),
        ]
    )


class TripNumber(TripEntity, NumberEntity):
    @property
    def native_value(self):
        return self.trip.current()[self.key]

    async def async_set_native_value(self, value):
        await self.trip.update(**{self.key: value})


class TripFloor(TripNumber):
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_native_min_value = 16
    _attr_native_max_value = 24
    _attr_native_step = 0.5


class TripRecovery(TripNumber):
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = 15
    _attr_native_max_value = 240
    _attr_native_step = 1


class HeatedArea(NumberEntity):
    """Update comparison metadata without restarting a running controller."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "heated_area_m2"
    _attr_icon = "mdi:floor-plan"
    _attr_native_unit_of_measurement = "m²"
    _attr_native_min_value = 1
    _attr_native_max_value = 100000
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX

    def __init__(self, entry):
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_heated_area_m2"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self._attr_extra_state_attributes = {
            "climatiq_plant": entry.entry_id,
            "climatiq_metric": "heated_area_m2",
        }

    @property
    def native_value(self):
        return self.entry.data.get("heated_area_m2")

    async def async_set_native_value(self, value):
        if type(value) not in (float, int) or not 1 <= value <= 100000:
            raise ValueError("Invalid heated area")
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, "heated_area_m2": value}
        )
        self.async_write_ha_state()
        async_dispatcher_send(self.hass, f"climatiq_area_{self.entry.entry_id}")
