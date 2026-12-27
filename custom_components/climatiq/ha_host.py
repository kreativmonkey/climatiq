"""Home Assistant implementation of the host port."""

from pathlib import Path

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN, mpc_forecast


def entry_store(hass, entry_id, name):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.{name}", private=True, atomic_writes=True
    )


class HomeAssistantHost:
    """One native config entry."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry

    @property
    def zone(self):
        return dt_util.DEFAULT_TIME_ZONE

    def now(self):
        return dt_util.utcnow()

    def local(self, moment):
        return dt_util.as_local(moment)

    def state(self, entity):
        return self.hass.states.get(entity)

    def storage(self, name):
        return entry_store(self.hass, self.entry.entry_id, name)

    def seed_path(self, suffix):
        return Path(
            self.hass.config.path("climatiq_import", self.entry.entry_id + suffix)
        )

    async def run(self, function, *args):
        return await self.hass.async_add_executor_job(function, *args)

    async def power_quarters(self, entity, now):
        """Read history in the Recorder's own executor."""
        from homeassistant.components.recorder import get_instance

        return await get_instance(self.hass).async_add_executor_job(
            mpc_forecast.recorder_quarters, self.hass, entity, now
        )

    def comfort_sensors(self):
        return {
            sensor.climate: sensor
            for sensor in self.hass.data.get(DOMAIN, ())
            if sensor.coordinator.config_entry is self.entry
        }
