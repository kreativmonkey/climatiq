"""Compressor and defrost monitoring from optional real HA signals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import logging

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from homeassistant.util import dt as dt_util

from . import DOMAIN

_LOGGER = logging.getLogger(__name__)

_VALID = {"on", "off"}


@dataclass
class MonitorData:
    starts: int | None = None
    runtime_s: float | None = None
    short_cycles: int | None = None
    stable_s: float | None = None
    defrost_s: float | None = None
    compressor_on_since: datetime | None = None
    compressor_start_observed: bool = False
    defrost_on_since: datetime | None = None
    frequency_hz: float | None = None


class PlantMonitor(DataUpdateCoordinator):
    """Accumulate only intervals bounded by usable binary sensor states."""

    def __init__(self, hass, entry):
        self.entry = entry
        self.compressor = entry.data.get("compressor_running")
        self.defrost = entry.data.get("defrost_active")
        self.frequency = entry.data.get("compressor_frequency")
        self.short_cycle_s = max(
            0.0, float(entry.data.get("short_cycle_minutes", 10)) * 60
        )
        super().__init__(
            hass, _LOGGER, name=f"{entry.title} monitoring", config_entry=entry
        )
        self.data = MonitorData()

    async def async_start(self):
        entities = [e for e in (self.compressor, self.defrost, self.frequency) if e]
        if entities:
            self.entry.async_on_unload(
                async_track_state_change_event(self.hass, entities, self._changed)
            )
            self.entry.async_on_unload(
                async_track_time_interval(
                    self.hass,
                    self._tick,
                    timedelta(minutes=1),
                    cancel_on_shutdown=True,
                )
            )
        now = dt_util.utcnow()
        for entity in entities:
            state = self.hass.states.get(entity)
            if entity == self.compressor:
                self._initial_binary(self.data, "compressor", state, now)
            elif entity == self.defrost:
                self._initial_binary(self.data, "defrost", state, now)
            elif entity == self.frequency:
                self._set_frequency(state)

    @callback
    def _changed(self, event):
        now = dt_util.utcnow()
        entity = event.data["entity_id"]
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        if entity == self.frequency:
            self._set_frequency(new)
        elif entity == self.compressor:
            self._binary_transition(self.data, "compressor", old, new, now)
        elif entity == self.defrost:
            self._binary_transition(self.data, "defrost", old, new, now)
        self.async_set_updated_data(self.data)

    @callback
    def _tick(self, _now):
        self.async_set_updated_data(self.data)

    def _set_frequency(self, state):
        if (
            not state
            or state.state in ("unknown", "unavailable")
            or state.attributes.get("unit_of_measurement") != "Hz"
            or state.attributes.get("device_class") != SensorDeviceClass.FREQUENCY
        ):
            self.data.frequency_hz = None
            return
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            value = math.nan
        self.data.frequency_hz = value if math.isfinite(value) and value >= 0 else None

    def _initial_binary(self, data, kind, state, now):
        if not state or state.state not in _VALID:
            return
        if kind == "compressor":
            data.starts = data.starts if data.starts is not None else 0
            data.runtime_s = data.runtime_s if data.runtime_s is not None else 0.0
            data.short_cycles = (
                data.short_cycles if data.short_cycles is not None else 0
            )
            data.stable_s = data.stable_s if data.stable_s is not None else 0.0
        else:
            data.defrost_s = data.defrost_s if data.defrost_s is not None else 0.0
        if state and state.state == "on":
            setattr(data, f"{kind}_on_since", now)

    def _binary_transition(self, data, kind, old, new, now):
        old_state = old.state if old and old.state in _VALID else None
        new_state = new.state if new and new.state in _VALID else None
        attr = f"{kind}_on_since"
        if new_state is None:
            if old_state == "on" and getattr(data, attr) is not None:
                self._close_interval(data, kind, now, complete=False)
            return
        if getattr(data, "starts" if kind == "compressor" else "defrost_s") is None:
            self._initial_binary(data, kind, new, now)
        if old_state is None:
            # The preceding state was not trustworthy; start measuring now,
            # but do not claim a compressor start.
            if new_state == "on":
                setattr(data, attr, now)
            return
        if old_state == new_state:
            return
        if new_state == "on":
            setattr(data, attr, now)
            if kind == "compressor":
                data.compressor_start_observed = True
                data.starts += 1
            return
        self._close_interval(data, kind, now)

    def _close_interval(self, data, kind, now, complete=True):
        attr = f"{kind}_on_since"
        started = getattr(data, attr)
        if started is None:
            return
        duration = max(0.0, (now - started).total_seconds())
        setattr(data, attr, None)
        if kind == "compressor":
            data.runtime_s = data.runtime_s or 0.0
            data.stable_s = data.stable_s or 0.0
            data.short_cycles = data.short_cycles or 0
            data.runtime_s += duration
            data.stable_s += max(0.0, duration - self.short_cycle_s)
            if (
                complete
                and data.compressor_start_observed
                and duration < self.short_cycle_s
            ):
                data.short_cycles += 1
            data.compressor_start_observed = False
        else:
            data.defrost_s = data.defrost_s or 0.0
            data.defrost_s += duration

    @property
    def current_runtime_s(self):
        return self._current_interval_s(self.data.compressor_on_since)

    @property
    def current_stable_s(self):
        duration = self.current_runtime_s
        return max(0.0, duration - self.short_cycle_s)

    @property
    def current_defrost_s(self):
        return self._current_interval_s(self.data.defrost_on_since)

    @staticmethod
    def _current_interval_s(started):
        if started is None:
            return 0.0
        return max(0.0, (dt_util.utcnow() - started).total_seconds())

    async def _async_update_data(self):
        return self.data


class MonitoringMetric(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator, metric, unit=None, device_class=None):
        super().__init__(coordinator)
        self._attr_translation_key = metric
        self._attr_unique_id = f"{coordinator.entry.entry_id}_monitor_{metric}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)},
            name=coordinator.entry.title,
        )
        self._attr_extra_state_attributes = {
            "climatiq_plant": coordinator.entry.entry_id,
            "climatiq_metric": metric,
        }
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = (
            SensorStateClass.MEASUREMENT
            if device_class == SensorDeviceClass.FREQUENCY
            else SensorStateClass.TOTAL_INCREASING
        )

    @property
    def native_value(self):
        value = getattr(self.coordinator.data, self.translation_key, None)
        if self.translation_key == "runtime_s" and value is not None:
            value += self.coordinator.current_runtime_s
        elif self.translation_key == "stable_s" and value is not None:
            value += self.coordinator.current_stable_s
        elif self.translation_key == "defrost_s" and value is not None:
            value += self.coordinator.current_defrost_s
        if value is None:
            return None
        if self.translation_key.endswith("_s"):
            return round(value / 60, 2)
        return value


async def monitoring_metrics(hass, entry):
    if not any(
        entry.data.get(key)
        for key in ("compressor_running", "defrost_active", "compressor_frequency")
    ):
        return []
    coordinator = PlantMonitor(hass, entry)
    await coordinator.async_start()
    entities = []
    if coordinator.compressor:
        entities.extend(
            [
                MonitoringMetric(coordinator, "starts"),
                MonitoringMetric(coordinator, "runtime_s", UnitOfTime.MINUTES),
                MonitoringMetric(coordinator, "short_cycles"),
                MonitoringMetric(coordinator, "stable_s", UnitOfTime.MINUTES),
            ]
        )
    if coordinator.defrost:
        entities.append(MonitoringMetric(coordinator, "defrost_s", UnitOfTime.MINUTES))
    if coordinator.frequency:
        entities.append(
            MonitoringMetric(
                coordinator,
                "frequency_hz",
                "Hz",
                SensorDeviceClass.FREQUENCY,
            )
        )

    return entities
