"""Home Assistant implementation of the host port."""

from datetime import timedelta
from pathlib import Path
import re

from homeassistant.const import UnitOfTemperature
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN, api, mpc_forecast
from .api import assess, control, fan_plan, preview, supports_report_interval
from .host import CommandError
from .selection_repairs import update_selection_issues
from .trip import settings as trip_settings


def entry_store(hass, entry_id, name):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.{name}", private=True, atomic_writes=True
    )


def thermal_store(hass, entry_id, *, rejected=False):
    """Thermal history is large, so it is serialized off the event loop."""
    if (
        type(entry_id) is not str
        or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", entry_id) is None
    ):
        raise ValueError("Invalid entry ID")
    return Store(
        hass,
        1,
        f"{DOMAIN}.{entry_id}.thermal" + (".rejected" if rejected else ""),
        private=True,
        atomic_writes=True,
        serialize_in_event_loop=False,
    )


def controller_store(hass, entry_id):
    return entry_store(hass, entry_id, "control")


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
        if name in ("thermal", "thermal.rejected"):
            return thermal_store(
                self.hass, self.entry.entry_id, rejected=name != "thermal"
            )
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

    async def power_means(self, entity, start, end):
        from homeassistant.components.recorder import get_instance

        return await get_instance(self.hass).async_add_executor_job(
            mpc_forecast.recorder_means, self.hass, entity, start, end
        )

    async def recorded(self, entities, start, end):
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states

        def read():
            history = get_significant_states(
                self.hass,
                dt_util.utc_from_timestamp(start),
                dt_util.utc_from_timestamp(end),
                list(entities),
                significant_changes_only=False,
            )
            return {
                entity: [
                    (
                        state.last_updated.timestamp(),
                        state.state,
                        {
                            k: state.attributes.get(k)
                            for k in (
                                "temperature",
                                "current_temperature",
                                "fan_mode",
                                "hvac_action",
                            )
                        },
                    )
                    for state in states
                ]
                for entity, states in history.items()
            }

        return await get_instance(self.hass).async_add_executor_job(read)

    def comfort_sensors(self):
        return {
            sensor.climate: sensor
            for sensor in self.hass.data.get(DOMAIN, ())
            if sensor.coordinator.config_entry is self.entry
        }

    async def command(self, domain, service, data):
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except HomeAssistantError as exc:
            raise CommandError from exc

    async def hourly_weather(self, entity):
        try:
            response = await self.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": entity, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        except HomeAssistantError as exc:
            raise CommandError from exc
        return response.get(entity, {}).get("forecast", [])

    async def supports_report_interval(self):
        return await supports_report_interval(self.hass, self.entry.data["url"])

    async def fan_plan(self, payload):
        return await fan_plan(self.hass, self.entry.data["url"], payload)

    async def control(self, payload, *, mode, readback=None):
        return await control(
            self.hass, self.entry.data["url"], payload, mode=mode, readback=readback
        )

    async def economy(self, payload):
        return await api._request(self.hass, self.entry.data["url"], "economy", payload)

    @property
    def celsius(self):
        return self.temperature_unit == UnitOfTemperature.CELSIUS

    @property
    def temperature_unit(self):
        return self.hass.config.units.temperature_unit

    @property
    def starting(self):
        return self.hass.state is not CoreState.running

    async def assess(self, payload):
        return await assess(self.hass, self.entry.data["url"], payload)

    async def preview(self, payload):
        return await preview(self.hass, self.entry.data["url"], payload)

    async def report_history(self, entities, *, hours):
        """Read history in the Recorder's own executor."""
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.history import get_significant_states

        end = self.now()

        def read():
            return get_significant_states(
                self.hass,
                end - timedelta(hours=hours),
                end,
                list(entities),
                include_start_time_state=False,
                significant_changes_only=False,
            )

        history = await get_instance(self.hass).async_add_executor_job(read)
        return {
            entity: [(state.last_updated.timestamp(), state.state) for state in states]
            for entity, states in history.items()
        }

    def shared_device(self, first, second):
        """Only trust a configured sibling with the same registered device."""
        if not first or not second or first == second:
            return None
        registry = er.async_get(self.hass)
        one, two = registry.async_get(first), registry.async_get(second)
        if (
            one
            and two
            and one.device_id
            and not one.disabled
            and not two.disabled
            and one.device_id == two.device_id
        ):
            return one.device_id
        return None

    def sensor_silent(self, issue_id, sensor, silent):
        issues = ir.async_get(self.hass)
        if silent == (issues.async_get_issue(DOMAIN, issue_id) is not None):
            return
        if not silent:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="room_sensor_not_reporting",
            translation_placeholders={"sensor": sensor},
        )

    def states(self, domain):
        return self.hass.states.async_all(domain)

    def watch(self, entities, changed):
        @callback
        def forward(event):
            data = event.data
            changed(data["entity_id"], data["old_state"], data["new_state"])

        self.entry.async_on_unload(
            async_track_state_change_event(self.hass, list(entities), forward)
        )

    def task(self, work, name):
        self.entry.async_create_task(self.hass, work, name)

    def trip_settings(self):
        return trip_settings(self.hass, self.entry.entry_id)

    def refresh(self, entity=None):
        for climate, sensor in self.comfort_sensors().items():
            if entity is None or climate == entity:
                sensor.async_write_ha_state()

    def selection_issues(self, data):
        update_selection_issues(self.hass, self.entry, data)

    def fault(self, message):
        return HomeAssistantError(message)

    def rejection(self, message):
        return ServiceValidationError(message)
