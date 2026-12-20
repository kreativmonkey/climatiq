"""Entry-local absence settings. A return is an absolute instant, even across DST."""

import asyncio
from datetime import UTC, datetime

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import DOMAIN

MODES = ("home", "away", "vacation")
DEFAULTS = dict(mode="home", return_ts=None, floor_c=18.0, max_recovery_minutes=60)


def trip_store(hass, entry_id):
    return Store(hass, 1, f"{DOMAIN}.trip.{entry_id}", atomic_writes=True)


def settings(hass, entry_id):
    """Return an independent snapshot, also safe during setup and unload."""
    trip = hass.data.get(f"{DOMAIN}.trip.{entry_id}")
    return trip.current() if trip else DEFAULTS.copy()


def _invalid(key):
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


def _validated(data):
    if not isinstance(data, dict) or data.keys() != DEFAULTS.keys():
        raise _invalid("invalid_trip")
    floor = data["floor_c"]
    minutes = data["max_recovery_minutes"]
    ts = data["return_ts"]
    if (
        data["mode"] not in MODES
        or type(floor) not in (int, float)
        or not 16 <= floor <= 24
        or type(minutes) not in (int, float)
        or not 15 <= minutes <= 240
        or int(minutes) != minutes
        or (
            ts is not None
            and (type(ts) not in (int, float) or not 0 < ts <= 253402300799)
        )
    ):
        raise _invalid("invalid_trip")
    if data["mode"] == "vacation" and ts is None:
        raise _invalid("trip_return_required")
    return dict(data, floor_c=float(floor), max_recovery_minutes=int(minutes))


async def async_setup_trip(hass, entry, coordinator):
    trip = Trip(coordinator)
    saved = await trip.store.async_load()
    if saved is not None:
        try:
            trip.data = _validated(saved)
        except ServiceValidationError:
            trip.data = DEFAULTS.copy()
        trip.data = trip.current()
        if trip.data != saved:
            await trip.save(trip.data)
    hass.data[trip.store.key] = trip
    entry.async_on_unload(trip.close)
    return trip


class Trip:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.store = trip_store(self.hass, coordinator.config_entry.entry_id)
        self.lock = asyncio.Lock()
        self.data = DEFAULTS.copy()
        self.cancel = None

    def current(self):
        ts = self.data["return_ts"]
        if ts is not None and ts <= dt_util.utcnow().timestamp():
            return dict(self.data, mode="home", return_ts=None)
        return self.data.copy()

    def close(self):
        self.hass.data.pop(self.store.key, None)
        if self.cancel:
            self.cancel()

    def schedule(self):
        if self.cancel:
            self.cancel()
            self.cancel = None
        if (ts := self.data["return_ts"]) is not None:
            self.cancel = async_track_point_in_utc_time(
                self.hass, self.expire, datetime.fromtimestamp(ts, UTC)
            )

    async def expire(self, now):
        # Re-evaluate under the lock in case the user moved the deadline.
        await self.update()

    async def save(self, data):
        await self.store.async_save(data)
        # Store can log a disk write failure without propagating it.
        if await self.store.async_load() != data:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="trip_save_failed"
            )

    async def update(self, **changes):
        async with self.lock:
            if self.hass.data.get(self.store.key) is not self:
                return
            data = _validated(self.current() | changes)
            if changes.get("mode") == "home":
                data["return_ts"] = None
            if "return_ts" in changes and (
                data["return_ts"] is None
                or data["return_ts"] <= dt_util.utcnow().timestamp()
            ):
                raise _invalid("trip_return_required")
            if data == self.data:
                return
            try:
                await self.save(data)
            except Exception:
                # The stored deadline remains binding even on disk failure.
                if self.current() != self.data:
                    self.coordinator.async_update_listeners()
                raise
            if self.hass.data.get(self.store.key) is not self:
                return
            self.data = data
            self.schedule()
            self.coordinator.async_update_listeners()
        await self.coordinator.async_request_refresh()


class TripEntity(CoordinatorEntity):
    """Settings remain editable when backend polling is unavailable."""

    _attr_has_entity_name = True

    def __init__(self, entry, key):
        super().__init__(entry.runtime_data)
        self.trip = self.coordinator.hass.data[f"{DOMAIN}.trip.{entry.entry_id}"]
        self.key = key
        self._attr_translation_key = f"trip_{key}"
        self._attr_unique_id = f"{entry.entry_id}_trip_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self._attr_extra_state_attributes = {
            "climatiq_plant": entry.entry_id,
            "climatiq_metric": f"trip_{key}",
        }

    @property
    def available(self):
        return True
