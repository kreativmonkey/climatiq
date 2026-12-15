"""Local comfort history and targeted, acknowledged hand-back to the executor."""

import asyncio
from collections.abc import Mapping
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

KINDS = ("too_cold", "too_warm", "comfortable", "too_loud", "draft")
ACK_TIMEOUT = 10
HISTORY_LIMIT = 500


def history(hass, entry_id):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.feedback", private=True, atomic_writes=True
    )


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _timestamp(value):
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    return parsed if parsed and parsed.tzinfo else None


def automation(status, entity_id, climate):
    """Report only a fresh, explicit and unambiguous executor mapping."""
    if not status or status.state in ("unknown", "unavailable"):
        return "disconnected", None
    attrs = status.attributes
    updated = _timestamp(attrs.get("climatiq_updated_at"))
    now = dt_util.utcnow()
    if not updated or not timedelta(0) <= now - updated <= timedelta(minutes=6):
        return "disconnected", None
    units = _mapping(attrs.get("climatiq_units"))
    heads = [
        name
        for name, device in _mapping(attrs.get("managed_climates")).items()
        if device == climate
    ]
    if (
        units.get(entity_id) != climate
        or len(heads) != 1
        or list(units.values()).count(climate) != 1
    ):
        return "disconnected", None
    head = heads[0]
    if head in _mapping(attrs.get("excluded_heads")):
        return "excluded", None
    if (
        status.state != "versuch"
        or attrs.get("plan_mode") != "experiment"
        or attrs.get("plan_valid") not in (True, "true")
    ):
        return "blocked", None
    paused = attrs.get("paused_heads")
    if not isinstance(paused, Mapping) or not isinstance(
        attrs.get("excluded_heads"), Mapping
    ):
        return "blocked", None
    if head in paused:
        until = _timestamp(paused[head])
        ready = attrs.get("resume_ready_heads")
        if until and until > now and isinstance(ready, (list, tuple)) and head in ready:
            return "paused", paused[head]
        return "blocked", None
    active = attrs.get("climatiq_active_heads")
    return (
        "active" if isinstance(active, (list, tuple)) and head in active else "blocked"
    ), None


async def _feedback(sensor, kind):
    entry = sensor.coordinator.config_entry
    store = history(sensor.hass, entry.entry_id)
    async with sensor.coordinator.feedback_lock:
        if sensor not in sensor.hass.data[DOMAIN]:
            raise ServiceValidationError("Room is no longer configured")
        records = await store.async_load() or []
        record = {
            "id": uuid4().hex,
            "at": dt_util.now().isoformat(),
            "climate": sensor.climate,
            "feedback": kind,
            "room_c": sensor.native_room_c,
            "min_c": sensor.unit["min_c"],
            "max_c": sensor.unit["max_c"],
        }
        updated = [*records[-(HISTORY_LIMIT - 1) :], record]
        await store.async_save(updated)
        if await store.async_load() != updated:
            raise HomeAssistantError("Could not verify local feedback storage")


async def _resume(sensor, until):
    if sensor.request or not sensor.available or sensor.automation != ("paused", until):
        raise ServiceValidationError(
            "Manual pause changed or automation is unavailable"
        )
    if sensor.coordinator.native:
        await sensor.coordinator.native.resume(sensor.climate, until)
        sensor.async_write_ha_state()
        return
    sensor.confirmation = asyncio.get_running_loop().create_future()
    sensor.request = {
        "id": uuid4().hex,
        "climate": sensor.climate,
        "status": sensor.status_id,
        "until": until,
        "expires": (dt_util.utcnow() + timedelta(seconds=ACK_TIMEOUT)).isoformat(),
    }
    try:
        sensor.async_write_ha_state()
        async with asyncio.timeout(ACK_TIMEOUT):
            accepted = await sensor.confirmation
        if not accepted or sensor.automation[0] != "active":
            raise HomeAssistantError("Executor did not confirm hand-back")
    except TimeoutError as exc:
        raise HomeAssistantError("Timed out waiting for the executor") from exc
    finally:
        sensor.request = None
        sensor.confirmation = None
        if sensor in sensor.hass.data[DOMAIN]:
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
            await _feedback(sensor, call.data["feedback"])
        else:
            await _resume(sensor, call.data["pause_until"])

    for service, fields in (
        ("feedback", {vol.Required("feedback"): vol.In(KINDS)}),
        ("resume", {vol.Required("pause_until"): str}),
    ):
        hass.services.async_register(
            DOMAIN,
            service,
            dispatch,
            schema=vol.Schema({vol.Required("entity_id"): cv.entity_id, **fields}),
        )
