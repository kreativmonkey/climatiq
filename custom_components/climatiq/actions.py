"""Local comfort history and explicit resumption of native control."""

from datetime import timedelta
from uuid import uuid4

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .comfort import DUPLICATE_WINDOW, THERMAL, load_records, timestamp

KINDS = ("too_cold", "too_warm", "comfortable", "too_loud", "draft")
HISTORY_LIMIT = 500


def history(hass, entry_id):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.feedback", private=True, atomic_writes=True
    )


def _publish_feedback(sensor, records):
    if (native := sensor.coordinator.native) and sensor.comfort_records != records:
        native.revision += 1
    for item in tuple(sensor.hass.data[DOMAIN]):
        if item.coordinator.config_entry is sensor.coordinator.config_entry:
            item.comfort_records = records
            item.comfort_storage_valid = True
            item.async_write_ha_state()


def _storage_failed(sensor):
    if native := sensor.coordinator.native:
        native.revision += 1
        native.heat_requests.clear()
    for item in tuple(sensor.hass.data[DOMAIN]):
        if item.coordinator.config_entry is sensor.coordinator.config_entry:
            item.comfort_storage_valid = False
            item.async_write_ha_state()


async def _load_feedback(sensor, store):
    try:
        return await load_records(store)
    except (HomeAssistantError, OSError, ValueError):
        _storage_failed(sensor)
        raise


async def _save_feedback(sensor, store, records):
    try:
        await store.async_save(records)
        if await store.async_load() != records:
            raise HomeAssistantError("Could not verify local feedback storage")
    except (HomeAssistantError, OSError, ValueError):
        _storage_failed(sensor)
        raise
    _publish_feedback(sensor, records)


async def _feedback(sensor, kind, confirmed=False, request_heat=False):
    if request_heat and (kind != "too_cold" or not confirmed):
        raise ServiceValidationError("Heating requires a confirmed cold report")
    entry = sensor.coordinator.config_entry
    store = history(sensor.hass, entry.entry_id)
    async with sensor.coordinator.feedback_lock:
        if sensor not in sensor.hass.data[DOMAIN]:
            raise ServiceValidationError("Room is no longer configured")
        records = await _load_feedback(sensor, store)
        now = dt_util.now()
        duplicate = next(
            (
                item
                for item in reversed(records)
                if item.get("climate") == sensor.climate
                and (
                    item.get("feedback") == kind
                    or (
                        kind in THERMAL
                        and isinstance(item.get("feedback"), str)
                        and item["feedback"] in THERMAL
                    )
                )
                and item.get("confirmed", False) is confirmed
                and (at := timestamp(item.get("at"))) is not None
                and timedelta(0) <= now - at < DUPLICATE_WINDOW
            ),
            None,
        )
        if (
            duplicate is not None
            and duplicate["feedback"] == kind
            and (not request_heat or duplicate.get("request_heat") is True)
        ):
            _publish_feedback(sensor, records)
            return
        record = {
            "id": uuid4().hex,
            "at": now.isoformat(),
            "confirmed": confirmed,
            **({"request_heat": True} if request_heat else {}),
            "climate": sensor.climate,
            "feedback": kind,
            "room_c": sensor.native_room_c,
            "min_c": sensor.unit["min_c"],
            "max_c": sensor.unit["max_c"],
        }
        updated = [*records[-(HISTORY_LIMIT - 1) :], record]
        await _save_feedback(sensor, store, updated)
        native = sensor.coordinator.native
        if native and confirmed and kind in THERMAL:
            native.cancel_heat(sensor.climate)
            if request_heat and sensor.available:
                native.request_heat(
                    sensor.climate,
                    record["id"],
                    sensor.comfort_preference().get(
                        "effective_max_c", sensor.unit["max_c"]
                    ),
                )
            sensor.async_write_ha_state()
    if native and request_heat and native.heat_requested(sensor.climate):
        await sensor.coordinator.async_request_refresh()


async def _remove_feedback(sensor, record_id=None):
    """Discard one report, or reset only this room, under the same write lock."""
    store = history(sensor.hass, sensor.coordinator.config_entry.entry_id)
    async with sensor.coordinator.feedback_lock:
        if sensor not in sensor.hass.data[DOMAIN]:
            raise ServiceValidationError("Room is no longer configured")
        records = await _load_feedback(sensor, store)
        matching = [
            item
            for item in records
            if item.get("climate") == sensor.climate
            and (record_id is None or item.get("id") == record_id)
        ]
        if record_id is not None and not matching:
            raise ServiceValidationError("Feedback does not belong to this room")
        await _save_feedback(
            sensor, store, [item for item in records if item not in matching]
        )
        if native := sensor.coordinator.native:
            native.cancel_heat(sensor.climate, record_id)
            sensor.async_write_ha_state()


async def _resume(sensor, until):
    native = sensor.coordinator.native
    if not native or not sensor.available or sensor.automation != ("paused", until):
        raise ServiceValidationError(
            "Manual pause changed or automation is unavailable"
        )
    await native.resume(sensor.climate, until)
    sensor.async_write_ha_state()


@callback
def register(hass):
    sensors = hass.data[DOMAIN] = set()

    async def dispatch(call):
        entity_id = call.data["entity_id"]
        sensor = next((item for item in sensors if item.entity_id == entity_id), None)
        if sensor is None:
            raise ServiceValidationError("Unknown ClimatIQ comfort sensor")
        if user_id := call.context.user_id:
            user = await hass.auth.async_get_user(user_id)
            if not user or not all(
                user.permissions.check_entity(target, POLICY_CONTROL)
                for target in (sensor.climate, entity_id)
            ):
                raise Unauthorized(context=call.context, entity_id=entity_id)
        if sensor not in sensors or sensor.entity_id != entity_id:
            raise ServiceValidationError("Room configuration changed")
        if call.service == "feedback":
            await _feedback(
                sensor,
                call.data["feedback"],
                call.data["confirmed"],
                call.data["request_heat"],
            )
        elif call.service == "discard_feedback":
            await _remove_feedback(sensor, call.data["record_id"])
        elif call.service == "reset_comfort":
            await _remove_feedback(sensor)
        else:
            await _resume(sensor, call.data["pause_until"])

    for service, fields in (
        (
            "feedback",
            {
                vol.Required("feedback"): vol.In(KINDS),
                vol.Optional("confirmed", default=False): cv.boolean,
                vol.Optional("request_heat", default=False): cv.boolean,
            },
        ),
        ("discard_feedback", {vol.Required("record_id"): str}),
        ("reset_comfort", {}),
        ("resume", {vol.Required("pause_until"): str}),
    ):
        hass.services.async_register(
            DOMAIN,
            service,
            dispatch,
            schema=vol.Schema({vol.Required("entity_id"): cv.entity_id, **fields}),
        )
