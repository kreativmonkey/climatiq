"""Confirmed local feedback learns suggestions, never device commands."""

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.core import Context
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq import actions, comfort


def report(now, day=0, kind="too_cold", climate="climate.a", **changes):
    return {
        "id": f"{climate}-{day}-{kind}",
        "at": (now - timedelta(days=day)).isoformat(),
        "climate": climate,
        "feedback": kind,
        "confirmed": True,
        "room_c": 21,
        "min_c": 20,
        "max_c": 23,
        **changes,
    }


def test_distinct_days_and_time_buckets():
    now = dt_util.now().replace(hour=10, minute=0, second=0, microsecond=0)
    records = [report(now, day) for day in range(3)]
    result = comfort.suggestion(records, "climate.a", 20, 23, now)
    assert result["mode"] == "observe_only"
    assert result["status"] == "suggested"
    assert result["baseline_target_c"] == 21.5
    assert result["suggested_target_c"] == 22
    assert result["days"] == 3
    assert (
        comfort.suggestion(records[:2], "climate.a", 20, 23, now)["status"]
        == "collecting"
    )
    assert comfort.suggestion(records, "climate.b", 20, 23, now)["days"] == 0
    assert (
        comfort.suggestion(records, "climate.a", 20, 23, now.replace(hour=18))["days"]
        == 0
    )
    assert comfort.suggestion(records, "climate.a", 21, 24, now)["days"] == 0


def test_duplicates_conflicts_and_comfortable_votes():
    now = dt_util.now().replace(hour=10)
    records = [report(now, 0)] * 100
    assert comfort.suggestion(records, "climate.a", 20, 23, now)["days"] == 1
    records = [
        report(now, day, kind)
        for day, kind in enumerate(("too_cold", "too_warm", "comfortable"))
    ]
    assert comfort.suggestion(records, "climate.a", 20, 23, now)["status"] == "balanced"
    records = [report(now, day) for day in range(3)]
    records.append(
        report(now, 0, "too_warm", at=(now + timedelta(seconds=1)).isoformat())
    )
    result = comfort.suggestion(
        records, "climate.a", 20, 23, now + timedelta(seconds=2)
    )
    assert result["days"] == 3
    assert result["status"] == "balanced"


@pytest.mark.parametrize("kind", ["draft", "too_loud"])
def test_fan_complaints_do_not_count_as_cold(kind):
    now = dt_util.now()
    result = comfort.suggestion(
        [report(now, day, kind) for day in range(10)], "climate.a", 20, 23, now
    )
    assert result["days"] == 0
    assert result["suggested_target_c"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"confirmed": False},
        {"confirmed": "true"},
        {"at": "broken"},
        {"at": "2020-01-01T10:00:00"},
        {"room_c": None},
        {"room_c": True},
        {"room_c": float("nan")},
        {"feedback": []},
        {"min_c": None},
    ],
)
def test_invalid_or_unconfirmed_records_are_not_evidence(changes):
    now = dt_util.now()
    result = comfort.suggestion(
        [report(now, day, **changes) for day in range(3)], "climate.a", 20, 23, now
    )
    assert result["days"] == 0


def test_old_and_future_reports_are_ignored():
    now = dt_util.now()
    assert (
        comfort.suggestion(
            [report(now, day) for day in (-1, 61, 62)], "climate.a", 20, 23, now
        )["days"]
        == 0
    )


@pytest.mark.parametrize(
    "low,high,kind,expected",
    [
        (20, 28, "too_cold", "suggested"),
        (16, 23, "too_warm", "suggested"),
        (20, 27.8, "too_cold", "suggested"),
        (16.2, 23, "too_warm", "suggested"),
        (20, 20.2, "too_warm", "suggested"),
        (20, 20.2, "too_cold", "suggested"),
        (20.12341, 20.12346, "too_cold", "suggested"),
        (20.12341, 20.12346, "too_warm", "suggested"),
        (15, 23, "too_cold", "unsupported_band"),
    ],
)
def test_suggestion_limits(low, high, kind, expected):
    now = dt_util.now()
    records = [report(now, day, kind, min_c=low, max_c=high) for day in range(3)]
    result = comfort.suggestion(records, "climate.a", low, high, now)
    assert result["status"] == expected
    if result["suggested_target_c"] is not None:
        assert low <= result["suggested_target_c"] <= high
        assert abs(result["suggested_target_c"] - result["baseline_target_c"]) <= 0.5
        assert abs(result["shift_c"]) <= 0.5
        assert result["min_limit_c"] == low and result["max_limit_c"] == high


@pytest.fixture
async def rooms(hass, enable_custom_integrations, aioclient_mock):
    for entity in ("climate.a", "climate.b"):
        hass.states.async_set(entity, "heat", {"current_temperature": 21})
    entry = MockConfigEntry(
        domain="climatiq",
        title="Test",
        data={
            "name": "Test",
            "url": "http://backend",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "units": [
                {"climate": entity, "temperature": None, "min_c": 20, "max_c": 23}
                for entity in ("climate.a", "climate.b")
            ],
        },
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(
        "http://backend/v1/assess",
        json={"comfort": ["within", "within"], "defrost_per_hour": None},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sensors = {sensor.climate: sensor for sensor in hass.data["climatiq"]}
    return entry, sensors


async def call(hass, sensor, service="feedback", **data):
    await hass.services.async_call(
        "climatiq", service, {"entity_id": sensor.entity_id, **data}, blocking=True
    )


async def test_real_services_confirm_dedupe_and_observe_only(hass, rooms):
    entry, sensors = rooms
    sensor = sensors["climate.a"]
    store = actions.history(hass, entry.entry_id)
    now = dt_util.now().replace(hour=10)
    # No confirmation means history only, even after three days.
    for day in (2, 1, 0):
        with patch.object(
            actions.dt_util, "now", return_value=now - timedelta(days=day)
        ):
            await call(hass, sensor, feedback="too_cold")
    assert sensor.extra_state_attributes["comfort_learning"]["days"] == 0
    for day in (2, 1, 0):
        with patch.object(
            actions.dt_util, "now", return_value=now - timedelta(days=day)
        ):
            await asyncio.gather(
                *(
                    call(hass, sensor, feedback="too_cold", confirmed=True)
                    for _ in range(3)
                )
            )
    records = await store.async_load()
    assert len(records) == 6
    with patch.object(comfort.dt_util, "now", return_value=now):
        learning = sensor.extra_state_attributes["comfort_learning"]
        assert learning["status"] == "suggested"
        assert learning["days"] == 3
        assert learning["suggested_target_c"] == 22
        assert (sensor.unit["min_c"], sensor.unit["max_c"]) == (20, 23)
        assert (
            sensors["climate.b"].extra_state_attributes["comfort_learning"]["days"] == 0
        )
    assert sensor.unit["min_c"] == 20 and sensor.unit["max_c"] == 23
    assert hass.states.get("climate.a").attributes == {"current_temperature": 21}
    assert not hass.services.has_service("climate", "set_temperature")
    assert "user_id" not in str(records)


async def test_discard_reset_scope_and_reload(hass, rooms):
    entry, sensors = rooms
    a, b = sensors["climate.a"], sensors["climate.b"]
    await call(hass, a, feedback="too_cold", confirmed=True)
    await call(hass, b, feedback="comfortable", confirmed=True)
    record_id = a.extra_state_attributes["comfort_feedback_last_id"]
    with pytest.raises(ServiceValidationError):
        await call(hass, b, "discard_feedback", record_id=record_id)
    await call(hass, a, "discard_feedback", record_id=record_id)
    assert a.extra_state_attributes["comfort_feedback_last_id"] is None
    records = await actions.history(hass, entry.entry_id).async_load()
    assert len(records) == 1 and records[0]["climate"] == "climate.b"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    b = next(
        sensor for sensor in hass.data["climatiq"] if sensor.climate == "climate.b"
    )
    assert b.extra_state_attributes["comfort_feedback_last_id"] == records[0]["id"]
    await call(hass, b, "reset_comfort")
    assert await actions.history(hass, entry.entry_id).async_load() == []


async def test_store_corruption_and_failed_save_are_not_overwritten(hass, rooms):
    entry, sensors = rooms
    sensor = sensors["climate.a"]
    store = actions.history(hass, entry.entry_id)
    await store.async_save({"unexpected": "preserve me"})
    with pytest.raises(HomeAssistantError):
        await call(hass, sensor, feedback="too_cold", confirmed=True)
    assert await store.async_load() == {"unexpected": "preserve me"}
    assert (
        sensor.extra_state_attributes["comfort_learning"]["status"] == "storage_error"
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    sensor = next(item for item in hass.data["climatiq"] if item.climate == "climate.a")
    assert (
        sensor.extra_state_attributes["comfort_learning"]["status"] == "storage_error"
    )
    await store.async_save([])
    with (
        patch.object(actions.Store, "async_save", return_value=None),
        pytest.raises(HomeAssistantError),
    ):
        await call(hass, sensor, feedback="too_cold", confirmed=True)
    assert await store.async_load() == []
    assert sensor.extra_state_attributes["comfort_learning"]["days"] == 0


async def test_learning_survives_reload_and_reset_only_affects_one_room(hass, rooms):
    entry, sensors = rooms
    now = dt_util.now().replace(hour=10)
    store = actions.history(hass, entry.entry_id)
    await store.async_save(
        [
            report(now, day, climate=climate)
            for climate in ("climate.a", "climate.b")
            for day in range(3)
        ]
    )
    with patch.object(comfort.dt_util, "now", return_value=now):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        sensors = {item.climate: item for item in hass.data["climatiq"]}
        for sensor in sensors.values():
            assert (
                sensor.extra_state_attributes["comfort_learning"]["status"]
                == "suggested"
            )
        await call(hass, sensors["climate.a"], "reset_comfort")
        assert (
            sensors["climate.a"].extra_state_attributes["comfort_learning"]["days"] == 0
        )
        assert (
            sensors["climate.b"].extra_state_attributes["comfort_learning"]["status"]
            == "suggested"
        )
        records = await store.async_load()
        assert len(records) == 3 and all(
            item["climate"] == "climate.b" for item in records
        )


async def test_failed_reset_does_not_remove_reports(hass, rooms):
    entry, sensors = rooms
    sensor = sensors["climate.a"]
    await call(hass, sensor, feedback="comfortable", confirmed=True)
    store = actions.history(hass, entry.entry_id)
    records = await store.async_load()
    with (
        patch.object(actions.Store, "async_save", return_value=None),
        pytest.raises(HomeAssistantError),
    ):
        await call(hass, sensor, "reset_comfort")
    assert await store.async_load() == records
    assert sensor.extra_state_attributes["comfort_feedback_last_id"] == records[0]["id"]
    assert (
        sensor.extra_state_attributes["comfort_learning"]["status"] == "storage_error"
    )


async def test_learning_history_is_removed_with_entry(hass, rooms):
    entry, sensors = rooms
    await call(hass, sensors["climate.a"], feedback="too_cold", confirmed=True)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await actions.history(hass, entry.entry_id).async_load() is None


@pytest.mark.parametrize(
    "service,data",
    [
        ("feedback", {"feedback": "too_cold", "confirmed": True}),
        ("discard_feedback", {"record_id": "missing"}),
        ("reset_comfort", {}),
    ],
)
async def test_learning_actions_require_existing_permissions(
    hass, rooms, service, data
):
    _, sensors = rooms
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "climatiq",
            service,
            {
                "entity_id": sensors["climate.a"].entity_id,
                **data,
            },
            blocking=True,
            context=Context(user_id="missing"),
        )


def learned(kinds, room=21.95, low=21.5, high=23):
    now = dt_util.now().replace(hour=8, minute=0)
    records = [
        report(now, day, kind, room_c=room, min_c=low, max_c=high)
        for day, kind in enumerate(reversed(kinds))
    ]
    return comfort.suggestion(records, "climate.a", low, high, now, active=True)


def test_native_feedback_moves_the_band_and_keeps_confirmed_comfort():
    cold, ok, warm = "too_cold", "comfortable", "too_warm"
    assert learned([cold, ok, cold])["shift_c"] == 0
    assert learned([cold, ok, cold, cold])["shift_c"] == 0.5
    assert learned([cold] * 3 + [ok] * 5)["shift_c"] == 0.5
    assert learned([warm] * 3)["shift_c"] == 0
    assert learned([warm] * 4)["shift_c"] == -0.5
    # Once below the new floor, the same temperature cannot ratchet it higher.
    result = learned([cold] * 12)
    assert (result["effective_min_c"], result["effective_max_c"]) == (22, 23.5)


@pytest.mark.parametrize(
    "kind,room,shift,limit",
    [("too_cold", 23, 1.5, "upper"), ("too_warm", 21.5, -1, "lower")],
)
def test_native_preferences_require_new_days_per_step_and_limit_drift(
    kind, room, shift, limit
):
    assert learned([kind] * 5, room)["shift_c"] == (0.5 if shift > 0 else -0.5)
    result = learned([kind] * 12, room)
    assert result["shift_c"] == shift
    assert result["review_limit"] == limit
    assert result["effective_max_c"] - result["effective_min_c"] == 1.5


@pytest.mark.parametrize(
    "kind,room,low,high", [("too_cold", 27, 26.5, 28), ("too_warm", 17, 16, 17.5)]
)
def test_native_hard_limits_do_not_squeeze_the_band(kind, room, low, high):
    result = learned([kind] * 4, room, low, high)
    assert (result["effective_min_c"], result["effective_max_c"]) == (low, high)
    assert result["shift_c"] == 0
