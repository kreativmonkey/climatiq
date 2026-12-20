"""Absence temperature and recovery limits."""

from homeassistant.components.number import NumberDeviceClass, NumberEntity
from homeassistant.const import UnitOfTemperature, UnitOfTime

from .trip import TripEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(
        [TripFloor(entry, "floor_c"), TripRecovery(entry, "max_recovery_minutes")]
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
