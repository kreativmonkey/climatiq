"""Optional return time in the Home Assistant time zone."""

from datetime import UTC, datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.util import dt as dt_util

from .trip import TripEntity, _invalid


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([TripReturn(entry, "return_ts")])


class TripReturn(TripEntity, DateTimeEntity):
    _attr_icon = "mdi:calendar-clock"

    @property
    def native_value(self):
        ts = self.trip.current()["return_ts"]
        return datetime.fromtimestamp(ts, UTC) if ts is not None else None

    async def async_set_value(self, value):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_util.get_default_time_zone())
        # Reject skipped local times. Preserve an explicit offset/fold in autumn.
        try:
            utc = value.astimezone(UTC)
            if utc.astimezone(value.tzinfo) != value:
                raise _invalid("trip_return_required")
        except (OverflowError, ValueError):
            raise _invalid("trip_return_required") from None
        await self.trip.update(return_ts=utc.timestamp())
