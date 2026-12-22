"""Exercise local feedback and safe rejection of retired controller coupling."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq import actions

STATUS = "sensor.test_executor"
CLIMATE = "climate.unit_a"


@pytest.fixture
async def room(hass, enable_custom_integrations, aioclient_mock):
    hass.states.async_set(CLIMATE, "heat", {"current_temperature": 21})
    entry = MockConfigEntry(
        domain="climatiq",
        title="Test",
        data={
            "name": "Test",
            "url": "http://backend",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "controller_status": STATUS,
            "units": [
                {"climate": CLIMATE, "temperature": None, "min_c": 20, "max_c": 23}
            ],
        },
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(
        "http://backend/v1/assess",
        json={"comfort": ["within"], "defrost_per_hour": None},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (sensor,) = hass.data["climatiq"]
    return entry, sensor.entity_id


async def call(hass, entity, service="feedback", context=None, **data):
    await hass.services.async_call(
        "climatiq",
        service,
        {"entity_id": entity, **data},
        blocking=True,
        context=context,
    )


async def test_history_is_local_bounded_and_removed(hass, room):
    entry, entity = room
    store = actions.history(hass, entry.entry_id)
    with patch.object(actions, "HISTORY_LIMIT", 3):
        await asyncio.gather(
            *(call(hass, entity, feedback=kind) for kind in actions.KINDS)
        )
    data = await store.async_load()
    assert len(data) == 3
    assert {item["feedback"] for item in data} == set(actions.KINDS[-3:])
    assert all(item["room_c"] == 21 and item["climate"] == CLIMATE for item in data)
    assert "user_id" not in str(data)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await actions.history(hass, entry.entry_id).async_load() is None
    with pytest.raises(ServiceValidationError):
        await call(hass, entity, feedback="too_warm")


async def test_unknown_unauthorized_and_failed_store(hass, room):
    entry, entity = room
    with pytest.raises(Unauthorized):
        await call(
            hass, entity, feedback="too_cold", context=Context(user_id="missing")
        )
    with pytest.raises(ServiceValidationError):
        await call(hass, "sensor.fake", feedback="too_cold")
    with pytest.raises(vol.Invalid):
        await call(hass, entity, feedback="off")
    with (
        patch.object(actions.Store, "async_save", return_value=None),
        pytest.raises(HomeAssistantError),
    ):
        await call(hass, entity, feedback="draft")
    assert await actions.history(hass, entry.entry_id).async_load() is None


@pytest.mark.parametrize("state", ["versuch", "active", "unknown", "unavailable"])
async def test_retired_status_is_inert_and_cannot_resume(hass, room, state):
    entry, entity = room
    until = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    hass.states.async_set(
        STATUS,
        state,
        {
            "climatiq_updated_at": dt_util.utcnow().isoformat(),
            "managed_climates": {"a": CLIMATE},
            "climatiq_units": {entity: CLIMATE},
            "plan_valid": True,
            "plan_mode": "experiment",
            "excluded_heads": {},
            "paused_heads": {"a": until},
            "resume_ready_heads": ["a"],
            "climatiq_ack": {"accepted": True},
        },
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.native is None
    attrs = hass.states.get(entity).attributes
    assert attrs["automation_state"] == "blocked"
    assert attrs["control_requires_confirmation"] is True
    assert attrs["pause_until"] is None
    assert "native_control" not in attrs and "climatiq_resume" not in attrs
    with pytest.raises(ServiceValidationError):
        await call(hass, entity, "resume", pause_until=until)
    assert "climatiq_resume" not in hass.states.get(entity).attributes
    await call(hass, entity, feedback="comfortable")
    assert len(await actions.history(hass, entry.entry_id).async_load()) == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.native is None


@pytest.mark.parametrize("offer", ["advance", "return"])
@pytest.mark.parametrize("carried", [True, False])
@pytest.mark.parametrize("health_available", [True, False])
async def test_old_planner_retries_comfort_without_economic_step(
    hass, offer, carried, health_available
):
    from custom_components.climatiq import api

    units = [{"blocked": False, "economic_step": offer}, {"blocked": False}]
    if carried:
        units.append({"blocked": False, "last_known": True, "setpoint_margin_c": 1})
    payload = {"request_id": "a" * 32, "units": units}
    health = (
        {"service": "climatiq", "api": 1, "heat_start": True}
        if health_available
        else api.BackendError()
    )
    command = {"index": 1, "from_c": 21, "to_c": 21.5}
    response = {"request_id": payload["request_id"], "command": command}
    with patch.object(
        api, "_request", side_effect=[api._UnsupportedRequest(), health, response]
    ) as request:
        assert (
            await api.control(hass, "http://backend", payload, mode="native") == command
        )
    assert [call.args[2] for call in request.call_args_list] == [
        "control",
        "health",
        "control",
    ]
    retry = request.call_args.args[3]
    assert retry == {
        **payload,
        "units": [{"blocked": False}, {"blocked": False}]
        + ([{"blocked": True}] if carried else []),
    }
    assert units[0]["economic_step"] == offer


async def test_advertised_economic_step_does_not_mask_bad_request(hass):
    from custom_components.climatiq import api

    payload = {"request_id": "a" * 32, "units": [{"economic_step": "advance"}]}
    health = {"service": "climatiq", "api": 1, "economic_step": True}
    with patch.object(
        api, "_request", side_effect=[api._UnsupportedRequest(), health]
    ) as request:
        with pytest.raises(api.BackendError):
            await api.control(hass, "http://backend", payload, mode="native")
    assert request.call_count == 2
