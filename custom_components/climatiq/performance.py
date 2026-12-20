"""Read local statistics once per outdoor system, independently of control."""

import asyncio
from datetime import timedelta
import logging
import math

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_utc_time_change,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter

from . import DOMAIN
from .benchmark import (
    MEASURED_DAYS,
    benchmark_metrics,
    comparison_boundaries,
    finite_number,
)
from .metrics import daily_metrics
from .monitoring import monitoring_metrics

_LOGGER = logging.getLogger(__name__)


class DailyStatistics(DataUpdateCoordinator):
    """Align the meter and weather series to completed Recorder bins."""

    def __init__(self, hass, entry):
        self.energy = entry.data.get("energy_sensor")
        self.outdoor = entry.data.get("outdoor_temperature")
        self.reference_c = entry.data.get("reference_c", 20.0)
        super().__init__(
            hass,
            _LOGGER,
            name=f"{entry.title} statistics",
            config_entry=entry,
            always_update=False,
        )

    async def _async_update_data(self):
        now = dt_util.utcnow()
        midnight = dt_util.start_of_local_day(dt_util.as_local(now))
        yesterday = dt_util.start_of_local_day(midnight.date() - timedelta(days=1))
        cutoff = dt_util.as_local(
            now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        )
        if not self.hass.services.has_service("recorder", "get_statistics"):
            return {}
        try:
            async with asyncio.timeout(12):
                response = await self.hass.services.async_call(
                    "recorder",
                    "get_statistics",
                    {
                        "statistic_ids": [
                            sensor for sensor in (self.energy, self.outdoor) if sensor
                        ],
                        "start_time": dt_util.as_utc(yesterday) - timedelta(minutes=5),
                        "end_time": cutoff,
                        "period": "5minute",
                        "types": ["sum", "mean"],
                        "units": {"energy": "kWh", "temperature": "°C"},
                    },
                    blocking=True,
                    return_response=True,
                )
        except (TimeoutError, HomeAssistantError):
            # Keep the plant and metric identifiers visible to the system card
            # while clearing stale values until the next successful read.
            _LOGGER.debug("Unable to read Recorder statistics", exc_info=True)
            return {}
        statistics = (response or {}).get("statistics", {})
        return daily_metrics(
            statistics.get(self.energy, []),
            statistics.get(self.outdoor, []),
            yesterday=yesterday,
            midnight=midnight,
            cutoff=cutoff,
            reference_c=self.reference_c,
        )


class BenchmarkStatistics(DataUpdateCoordinator):
    """Fetch longer-term Recorder statistics outside the control and setup paths."""

    def __init__(self, hass, entry, energy, outdoor):
        self.energy = energy
        self.outdoor = outdoor
        self.reference_c = entry.data.get("reference_c", 20.0)
        self._refresh_task = None
        super().__init__(
            hass,
            _LOGGER,
            name=f"{entry.title} heating comparison",
            config_entry=entry,
            always_update=False,
        )

    @callback
    def start(self):
        self.config_entry.async_on_unload(async_at_started(self.hass, self._schedule))
        self.config_entry.async_on_unload(
            async_track_time_change(
                self.hass, self._rollover, hour=[0, 4], minute=20, second=30
            )
        )

    @callback
    def _schedule(self, _):
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = self.config_entry.async_create_background_task(
                self.hass, self.async_refresh(), "ClimatIQ heating comparison"
            )

    @callback
    def _rollover(self, now):
        attrs = self.data.attributes if self.data else {}
        if (
            attrs.get("comparison_end") != now.date().isoformat()
            or attrs.get("measured_days") != MEASURED_DAYS
        ):
            self._schedule(now)

    async def _async_update_data(self):
        end = dt_util.start_of_local_day()
        boundaries = comparison_boundaries(end, 56)
        # Some time zones have local midnights between Recorder's UTC hours.
        # Short-term bins preserve exact accounting there, within their retention.
        width = (
            300 if any(boundary.timestamp() % 3600 for boundary in boundaries) else 3600
        )
        period = "hour" if width == 3600 else "5minute"
        response = None
        failure = None
        if self.hass.services.has_service("recorder", "get_statistics"):
            try:
                async with asyncio.timeout(12):
                    response = await self.hass.services.async_call(
                        "recorder",
                        "get_statistics",
                        {
                            "statistic_ids": [self.energy, self.outdoor],
                            "start_time": dt_util.as_utc(boundaries[0])
                            - timedelta(seconds=width),
                            "end_time": dt_util.as_utc(boundaries[-1]),
                            "period": period,
                            "types": ["sum", "mean"],
                            "units": {"energy": "kWh", "temperature": "°C"},
                        },
                        blocking=True,
                        return_response=True,
                    )
            except (TimeoutError, HomeAssistantError):
                _LOGGER.debug(
                    "Unable to read Recorder comparison statistics", exc_info=True
                )
                failure = "recorder_error"
        else:
            failure = "recorder_unavailable"
        statistics = (response or {}).get("statistics", {})

        def compare(days):
            return benchmark_metrics(
                statistics.get(self.energy, []),
                statistics.get(self.outdoor, []),
                boundaries=days,
                width=width,
                reference_c=self.reference_c,
            )

        # Prefer recent operating conditions. Expand on coverage failures
        # only, never because the estimated savings or fit look unfavourable.
        result = compare(comparison_boundaries(end))
        if result.attributes["comparison_quality"] in {
            "insufficient_weather_overlap",
            "insufficient_weather_variation",
            "insufficient_baseline",
        }:
            result = compare(boundaries)
        if failure is not None:
            result.attributes["comparison_quality"] = failure
        return result


class PlantMetric(SensorEntity):
    """Metrics share the system device and are never room control targets."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry, metric):
        self._attr_translation_key = metric
        self._attr_unique_id = f"{entry.entry_id}_metric_{metric}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title
        )
        self._attr_extra_state_attributes = {
            "climatiq_plant": entry.entry_id,
            "climatiq_metric": metric,
        }


class DailyMetric(CoordinatorEntity, PlantMetric):
    def __init__(self, coordinator, metric):
        CoordinatorEntity.__init__(self, coordinator)
        PlantMetric.__init__(self, coordinator.config_entry, metric)
        if metric.startswith("energy_"):
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        else:
            self._attr_extra_state_attributes["reference_c"] = coordinator.reference_c
            if metric.startswith("intensity_"):
                self._attr_native_unit_of_measurement = "kWh/Kd"
                self._attr_icon = "mdi:thermometer-lines"
            else:
                self._attr_native_unit_of_measurement = "Kd"
                self._attr_icon = "mdi:weather-snowy"

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get(self.translation_key)


class BenchmarkMetric(CoordinatorEntity, PlantMetric):
    def __init__(self, coordinator, metric):
        CoordinatorEntity.__init__(self, coordinator)
        PlantMetric.__init__(self, coordinator.config_entry, metric)
        if metric == "counterfactual_energy_7d":
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        elif metric == "savings_7d":
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_icon = "mdi:chart-line"
        elif metric == "area_intensity_7d":
            self._attr_native_unit_of_measurement = "Wh/(m²·Kd)"
            self._attr_icon = "mdi:floor-plan"
        else:
            self._attr_native_unit_of_measurement = "kWh/Kd"
            self._attr_icon = "mdi:thermometer-lines"

    def _area(self):
        area = finite_number(self.coordinator.config_entry.data.get("heated_area_m2"))
        return area if area is not None and area > 0 else None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.translation_key == "area_intensity_7d":
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"climatiq_area_{self.coordinator.config_entry.entry_id}",
                    self.async_write_ha_state,
                )
            )

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        attrs = self._attr_extra_state_attributes | (data.attributes if data else {})
        if (
            self.translation_key == "area_intensity_7d"
            and (area := self._area()) is not None
        ):
            attrs["heated_area_m2"] = area
        return attrs

    @property
    def native_value(self):
        data = self.coordinator.data
        if data is None:
            return None
        if self.translation_key == "area_intensity_7d":
            area = self._area()
            intensity = data.values.get("intensity_7d")
            value = intensity / area * 1000 if intensity is not None and area else None
        else:
            value = data.values.get(self.translation_key)
        return round(value, 3) if value is not None and math.isfinite(value) else None


class PowerMetric(PlantMetric):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry):
        super().__init__(entry, "power")
        self.source = entry.data["power_sensor"]

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(self.hass, self.source, self._changed)
        )

    @callback
    def _changed(self, event):
        self.async_write_ha_state()

    @property
    def native_value(self):
        source = self.hass.states.get(self.source)
        if (
            not source
            or source.attributes.get("device_class") != "power"
            or "climatiq_metric" in source.attributes
        ):
            return None
        unit = source.attributes.get("unit_of_measurement")
        if unit not in ("W", "kW", "MW"):
            return None
        try:
            watts = PowerConverter.convert(float(source.state), unit, UnitOfPower.WATT)
        except (ValueError, TypeError, OverflowError):
            return None
        return round(watts, 2) if math.isfinite(watts) and watts >= 0 else None


async def plant_metrics(hass, entry):
    """Keep control and room readings available even without Recorder."""
    entities = []
    entities.extend(await monitoring_metrics(hass, entry))
    if entry.data.get("power_sensor"):
        entities.append(PowerMetric(entry))
    energy = entry.data.get("energy_sensor")
    outdoor = entry.data.get("outdoor_temperature")
    if not energy and not outdoor:
        return entities
    coordinator = DailyStatistics(hass, entry)
    for period in ("today", "yesterday"):
        if energy:
            entities.append(DailyMetric(coordinator, "energy_" + period))
        if outdoor:
            entities.append(DailyMetric(coordinator, "degree_days_" + period))
        if energy and outdoor:
            entities.append(DailyMetric(coordinator, "intensity_" + period))

    async def refresh(now):
        await coordinator.async_refresh()

    entry.async_on_unload(
        async_track_utc_time_change(
            hass, refresh, minute=list(range(0, 60, 5)), second=45
        )
    )
    await coordinator.async_refresh()
    if energy and outdoor:
        benchmark = BenchmarkStatistics(hass, entry, energy, outdoor)
        entities.extend(
            BenchmarkMetric(benchmark, name)
            for name in (
                "intensity_7d",
                "area_intensity_7d",
                "counterfactual_energy_7d",
                "savings_7d",
            )
        )
        benchmark.start()
    return entities
