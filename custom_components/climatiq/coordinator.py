"""Home Assistant schedule around the polling cycle."""

from datetime import timedelta
import logging

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cycle import VENTILATION_INPUTS, PollingCycle
from .ha_host import HomeAssistantHost
from .host import PollError

_LOGGER = logging.getLogger(__name__)


class ClimatIQCoordinator(PollingCycle, DataUpdateCoordinator):
    def __init__(self, hass, entry):
        PollingCycle.__init__(self, HomeAssistantHost(hass, entry), entry)
        DataUpdateCoordinator.__init__(
            self,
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

    async def _async_update_data(self):
        try:
            return await self.poll()
        except PollError as exc:
            raise UpdateFailed(str(exc)) from exc
