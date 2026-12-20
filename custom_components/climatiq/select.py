"""Trip mode selection."""

from homeassistant.components.select import SelectEntity

from .trip import MODES, TripEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([TripMode(entry, "mode")])


class TripMode(TripEntity, SelectEntity):
    _attr_options = list(MODES)
    _attr_icon = "mdi:bag-suitcase"

    @property
    def current_option(self):
        return self.trip.current()["mode"]

    async def async_select_option(self, option):
        await self.trip.update(mode=option)
