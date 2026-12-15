"""Exercise the actual HA service registry, local storage and executor protocol."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.core import Context, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers.event import async_track_state_change_event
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


def status(entity, until, **changes):
    return {
        "climatiq_updated_at": dt_util.utcnow().isoformat(),
        "managed_climates": {"a": CLIMATE},
        "climatiq_units": {entity: CLIMATE},
        "plan_valid": True,
        "plan_mode": "experiment",
        "excluded_heads": {},
        "paused_heads": {"a": until},
        "resume_ready_heads": ["a"],
        "climatiq_active_heads": [],
        **changes,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"plan_valid": False},
        {"resume_ready_heads": []},
        {"plan_mode": "shadow"},
        {"excluded_heads": {"a": "protected"}},
        {"climatiq_units": {}},
        {"managed_climates": {"a": CLIMATE, "b": CLIMATE}},
        {"climatiq_updated_at": "2020-01-01T00:00:00Z"},
    ],
)
async def test_blocked_resume(hass, room, changes):
    _, entity = room
    until = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    hass.states.async_set(STATUS, "versuch", status(entity, until, **changes))
    await hass.async_block_till_done()
    assert hass.states.get(entity).attributes["automation_state"] in (
        "blocked",
        "disconnected",
        "excluded",
    )
    with pytest.raises(ServiceValidationError):
        await call(hass, entity, "resume", pause_until=until)
    assert "climatiq_resume" not in hass.states.get(entity).attributes


@pytest.mark.parametrize("accepted", [False, True, None])
async def test_no_false_ack(hass, room, accepted):
    _, entity = room
    until = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    hass.states.async_set(STATUS, "versuch", status(entity, until))
    with pytest.raises(ServiceValidationError):
        await call(hass, entity, "resume", pause_until="older")

    @callback
    def reply(event):
        request = event.data["new_state"].attributes.get("climatiq_resume")
        if request:
            ack = {
                "id": request["id"] if accepted is not None else "unrelated",
                "accepted": accepted,
            }
            hass.states.async_set(
                STATUS, "versuch", status(entity, until, climatiq_ack=ack)
            )

    remove = async_track_state_change_event(hass, entity, reply)
    try:
        with (
            patch.object(actions, "ACK_TIMEOUT", 0.15),
            pytest.raises(HomeAssistantError),
        ):
            await call(hass, entity, "resume", pause_until=until)
        assert "climatiq_resume" not in hass.states.get(entity).attributes
    finally:
        remove()


async def test_ha_to_executor_handback(hass, room):
    from ac_optimizer.tests import test_executor as adapter

    entry, entity = room
    case = adapter.AppTest()
    case.setUp()
    try:
        case.now = dt_util.utcnow()
        case.plan = adapter.make_plan(now=case.now)
        case.args["status_entity"] = STATUS
        app = case.resume_app()
        app.heads["zone_c"]["comfort_sensor"] = entity
        app.climatiq_units = {entity: CLIMATE}
        app._publish("versuch", case.now)
        hass.states.async_set(STATUS, "versuch", app.set_states[-1][1]["attributes"])
        until = app.state["paused"]["zone_c"]

        @callback
        def relay(event):
            request = event.data["new_state"].attributes.get("climatiq_resume")
            if request:
                case.states[entity] = adapter.ha_state(
                    "within", {"climatiq_resume": dict(request)}
                )
                app._now = dt_util.utcnow
                app._on_resume(
                    entity, "climatiq_resume", None, dict(request), gen=app._gen
                )
                hass.states.async_set(
                    STATUS, "versuch", app.set_states[-1][1]["attributes"]
                )

        remove = async_track_state_change_event(hass, entity, relay)
        try:
            with patch.object(actions, "ACK_TIMEOUT", 1):
                await call(hass, entity, "resume", pause_until=until)
        finally:
            remove()
        assert hass.states.get(entity).attributes["automation_state"] == "active"
        assert set(app.state["paused"]) == {"zone_d"}
        assert (
            not app.calls
            and await actions.history(hass, entry.entry_id).async_load() is None
        )
    finally:
        case.doCleanups()
