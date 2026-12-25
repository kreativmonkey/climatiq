from unittest.mock import patch
import json
from pathlib import Path
from copy import deepcopy
from datetime import timedelta

import pytest

from homeassistant import config_entries
from homeassistant.helpers import area_registry, entity_registry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.climatiq import api

URL = "http://local-climatiq:8099"
SETUP = {"url": URL, "name": "Test", "climate": ["climate.one"]}
LIMITS = {"min_c": 20, "max_c": 23}


def test_urls():
    assert api.normalize_url(URL + "/") == URL
    for url in (
        "file:///etc",
        "https://user:password@test",
        "http://host/test",
        "http://host?key=value",
        "http://",
    ):
        with pytest.raises(ValueError):
            api.normalize_url(url)


async def test_manual_and_supervisor_discovery(hass):
    assert api.suggest_url(hass) == ""
    with (
        patch.object(hass.config, "components", {"hassio"}),
        patch(
            "homeassistant.components.hassio.get_addons_info",
            return_value={"local_climatiq": {}, "other": {}},
        ) as apps,
    ):
        assert api.suggest_url(hass) == URL
        apps.return_value = {"abc12345_climatiq": {}}
        assert api.suggest_url(hass) == "http://abc12345-climatiq:8099"
        apps.return_value = {"local_climatiq": {}, "abc12345_climatiq": {}}
        assert api.suggest_url(hass) == ""


async def start(hass):
    result = await hass.config_entries.flow.async_init(
        "climatiq", context={"source": config_entries.SOURCE_USER}
    )
    assert result["step_id"] == "user"
    return result["flow_id"]


async def test_unreachable_and_duplicate(
    hass, enable_custom_integrations, aioclient_mock
):
    flow = await start(hass)
    hass.states.async_set("climate.one", "heat")
    aioclient_mock.get(URL + "/v1/health", status=503)
    result = await hass.config_entries.flow.async_configure(flow, SETUP)
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(
        flow, {**SETUP, "climate": ["climate.one"] * 2}
    )
    assert result["errors"] == {"climate": "duplicate_climate"}


@pytest.mark.parametrize("count", [1, 2])
async def test_flow_and_entities(
    hass, enable_custom_integrations, aioclient_mock, count
):
    flow = await start(hass)
    area = area_registry.async_get(hass).async_create("Room")
    registry = entity_registry.async_get(hass)
    for domain, name in (("climate", "one"), ("sensor", "room")):
        item = registry.async_get_or_create(
            domain, "demo", name, suggested_object_id=name
        )
        registry.async_update_entity(item.entity_id, area_id=area.id)
    hass.states.async_set("climate.one", "heat", {"current_temperature": 21})
    hass.states.async_set("climate.two", "heat", {"current_temperature": 24})
    hass.states.async_set(
        "sensor.room",
        "68",
        {"device_class": "temperature", "unit_of_measurement": "°F"},
    )
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    climates = ["climate.one", "climate.two"][:count]
    aioclient_mock.post(
        URL + "/v1/assess",
        json={"comfort": ["within", "above"][:count], "defrost_per_hour": None},
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {**SETUP, "climate": climates}
    )
    assert result["step_id"] == "room"
    field = next(key for key in result["data_schema"].schema if key == "temperature")
    assert field.description["suggested_value"] == "sensor.room"
    result = await hass.config_entries.flow.async_configure(
        flow, {**LIMITS, "min_c": 23}
    )
    assert result["errors"] == {"min_c": "invalid_range"}
    result = await hass.config_entries.flow.async_configure(
        flow, {**LIMITS, "temperature": "sensor.room"}
    )
    if count == 2:
        assert result["step_id"] == "room"
        result = await hass.config_entries.flow.async_configure(flow, LIMITS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert "controller_status" not in entry.data
    assert entry.data["enable_preview"] is False
    assert entry.data["shadow_control"] is False
    assert "native_control" not in entry.data

    assert [item["slot"] for item in entry.data["units"]] == list(range(count))
    entities = [
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("climatiq_system") == entry.entry_id
    ]
    assert len(entities) == count
    assert entities[0].attributes["room_c"] == 20
    assert entities[0].state == "within"
    if count == 2:
        assert entities[1].attributes["room_c"] == 24
    assert "climate." not in str(aioclient_mock.mock_calls[-1][2])
    other = await start(hass)
    rejected = await hass.config_entries.flow.async_configure(other, SETUP)
    assert rejected["errors"] == {"climate": "duplicate_climate"}
    hass.states.async_set("sensor.room", STATE_UNAVAILABLE)
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        URL + "/v1/assess",
        json={"comfort": ["unknown", "above"][:count], "defrost_per_hour": None},
    )
    await entry.runtime_data.async_refresh()
    assert hass.states.get(entities[0].entity_id).attributes["room_c"] is None
    aioclient_mock.clear_requests()
    aioclient_mock.post(URL + "/v1/assess", json={"comfort": []})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(entities[0].entity_id).state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is config_entries.ConfigEntryState.NOT_LOADED
    assert hass.states.get(entities[0].entity_id).state == STATE_UNAVAILABLE
    assert (await hass.config_entries.async_remove(entry.entry_id))[
        "require_restart"
    ] is False
    await hass.async_block_till_done()
    assert hass.states.get(entities[0].entity_id) is None


async def test_reconfigure_and_ambiguous_sensor(
    hass, enable_custom_integrations, aioclient_mock
):
    flow = await start(hass)
    area = area_registry.async_get(hass).async_create("Room")
    registry = entity_registry.async_get(hass)
    for domain, name in (("climate", "one"), ("sensor", "first"), ("sensor", "second")):
        entity = registry.async_get_or_create(
            domain, "demo", name, suggested_object_id=name
        )
        registry.async_update_entity(entity.entity_id, area_id=area.id)
        if domain == "sensor":
            hass.states.async_set(
                entity.entity_id,
                "22",
                {"device_class": "temperature", "unit_of_measurement": "°C"},
            )
    hass.states.async_set("climate.one", "heat", {"current_temperature": 21})
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    aioclient_mock.post(
        URL + "/v1/assess", json={"comfort": ["within"], "defrost_per_hour": None}
    )
    result = await hass.config_entries.flow.async_configure(flow, SETUP)
    field = next(key for key in result["data_schema"].schema if key == "temperature")
    assert not field.description
    result = await hass.config_entries.flow.async_configure(
        flow, {**LIMITS, "temperature": "sensor.first"}
    )
    await hass.async_block_till_done()
    entry = result["result"]
    original_id = next(
        state.entity_id
        for state in hass.states.async_all("sensor")
        if state.attributes.get("climatiq_system")
    )
    registry.async_update_entity("climate.one", new_entity_id="climate.renamed")
    hass.states.async_remove("climate.one")
    hass.states.async_set("climate.renamed", "heat", {"current_temperature": 21})
    result = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["step_id"] == "reconfigure"
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Changed", "outdoor_temperature": "sensor.first"}
    )
    assert result["step_id"] == "room"
    result = await hass.config_entries.flow.async_configure(
        flow, {**LIMITS, "climate": "climate.renamed", "temperature": "sensor.first"}
    )
    assert result["errors"] == {"temperature": "invalid_sensor"}
    result = await hass.config_entries.flow.async_configure(
        flow, {"climate": "climate.renamed", "min_c": 19, "max_c": 22}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.title == "Changed"
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.data["units"] == [
        {
            "climate": "climate.renamed",
            "temperature": None,
            "min_c": 19,
            "max_c": 22,
            "slot": 0,
        }
    ]
    assert (
        hass.states.get(original_id).attributes["climate_entity"] == "climate.renamed"
    )
    assert len(hass.config_entries.async_entries("climatiq")) == 1


def suggested(result):
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def test_removal_keeps_remaining_room_and_registry(
    hass, enable_custom_integrations, aioclient_mock
):
    for climate in ("climate.one", "climate.two", "climate.three"):
        hass.states.async_set(climate, "heat", {"current_temperature": 21})
    aioclient_mock.post(
        URL + "/v1/assess",
        json={"comfort": ["within", "within"], "defrost_per_hour": None},
    )
    entry, result = await plant(
        hass, aioclient_mock, [unit("climate.one"), unit("climate.two")]
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    before = {sensor.climate: sensor.entity_id for sensor in hass.data["climatiq"]}
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    await configure(flow, {**SETUP, "climate": ["climate.three"]})
    await configure(flow, {"remove": True})
    await configure(flow, LIMITS)
    result = await configure(flow, LIMITS)
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    after = {sensor.climate: sensor.entity_id for sensor in hass.data["climatiq"]}
    assert set(after) == {"climate.two", "climate.three"}
    assert before["climate.two"] == after["climate.two"]
    assert entity_registry.async_get(hass).async_get(before["climate.one"]) is None
    assert hass.states.get("climate.one").state == "heat"


async def plant(hass, aioclient_mock, units, **extra):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain="climatiq",
        title="Original",
        data={
            "url": URL,
            "name": "Original",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "units": units,
            **extra,
        },
    )
    entry.add_to_hass(hass)
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    result = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    return entry, result


def unit(climate, low=20, high=23, **extra):
    return {
        "climate": climate,
        "temperature": None,
        "min_c": low,
        "max_c": high,
        **extra,
    }


async def test_manage_add_remove_rename_preserves_slots(
    hass, enable_custom_integrations, aioclient_mock
):
    # Legacy units have no slot; unit zero disappears, unit one is renamed.
    hass.states.async_set("climate.renamed", "heat")
    hass.states.async_set("climate.new", "heat")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.removed"), unit("climate.old", 18, 25, retained="yes")],
        retained_setting="yes",
    )
    flow = result["flow_id"]
    assert suggested(result)["climate"] == []
    result = await hass.config_entries.flow.async_configure(
        flow, {**SETUP, "climate": ["climate.new"]}
    )
    assert result["step_id"] == "room"
    assert suggested(result)["climate"] == "climate.removed"
    result = await hass.config_entries.flow.async_configure(flow, {"remove": True})
    assert suggested(result)["min_c"] == 18
    assert suggested(result)["max_c"] == 25
    # Limits omitted deliberately: preserve the existing values after a rename.
    result = await hass.config_entries.flow.async_configure(
        flow, {"climate": "climate.renamed"}
    )
    assert result["step_id"] == "room"
    # No partial writes before the final room.
    assert entry.data["units"][0]["climate"] == "climate.removed"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {**LIMITS, "climate": "climate.new"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["retained_setting"] == "yes"
    assert entry.data["units"][0] == unit(
        "climate.renamed", 18, 25, retained="yes", slot=1
    )
    assert isinstance(entry.data["units"][1]["slot"], str)
    assert entry.data["units"][1]["slot"] != "1"
    assert "controller_status" not in entry.data
    assert entry.data["enable_preview"] is False


async def test_manage_reordered_slots_and_clear_coupling(
    hass, enable_custom_integrations, aioclient_mock
):
    hass.states.async_set("climate.two", "heat")
    hass.states.async_set("climate.one", "heat")
    hass.states.async_set("sensor.controller", "active")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.two", 18, 25, slot=1), unit("climate.one", slot=0)],
        controller_status="sensor.controller",
        enable_preview=True,
    )
    flow = result["flow_id"]
    assert "controller_status" not in suggested(result)
    assert "controller_status" not in result["data_schema"].schema
    assert suggested(result)["enable_preview"] is True
    result = await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Changed", "enable_preview": False}
    )
    result = await hass.config_entries.flow.async_configure(flow, {})
    assert suggested(result)["min_c"] == 20
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, {})
        assert result["step_id"] == "control_release_confirm"
        assert entry.data["controller_status"] == "sensor.controller"
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert [item["slot"] for item in entry.data["units"]] == [1, 0]
    assert [item["min_c"] for item in entry.data["units"]] == [18, 20]
    assert "controller_status" not in entry.data
    assert entry.data["enable_preview"] is False


async def test_manage_validation_and_last_unit(
    hass, enable_custom_integrations, aioclient_mock
):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    hass.states.async_set("climate.one", "heat")
    hass.states.async_set("climate.other", "heat")
    hass.states.async_set("sensor.controller", "active")
    hass.states.async_set("binary_sensor.controller", "on")
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    other = MockConfigEntry(domain="climatiq", data={"units": [unit("climate.other")]})
    other.add_to_hass(hass)
    for climate in (["climate.one"], ["climate.other"], ["climate.other"] * 2):
        result = await hass.config_entries.flow.async_configure(
            flow, {**SETUP, "climate": climate}
        )
        assert result["errors"]["climate"] == "duplicate_climate"
    result = await hass.config_entries.flow.async_configure(
        flow,
        {
            "url": URL,
            "name": "Changed",
            "enable_preview": True,
        },
    )
    result = await hass.config_entries.flow.async_configure(flow, {"remove": True})
    assert result["errors"] == {"base": "no_units"}
    result = await hass.config_entries.flow.async_configure(
        flow, {"climate": "climate.other"}
    )
    assert result["errors"] == {"climate": "duplicate_climate"}
    assert entry.data["name"] == "Original"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, {})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert "controller_status" not in entry.data
    assert entry.data["enable_preview"] is True


async def test_manage_final_duplicate_check(
    hass, enable_custom_integrations, aioclient_mock
):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    hass.states.async_set("climate.one", "heat")
    hass.states.async_set("climate.two", "heat")
    entry, result = await plant(
        hass, aioclient_mock, [unit("climate.one"), unit("climate.two")]
    )
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Changed"}
    )
    await hass.config_entries.flow.async_configure(flow, {})
    other = MockConfigEntry(domain="climatiq", data={"units": [unit("climate.one")]})
    other.add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(flow, {"remove": True})
    assert result["reason"] == "duplicate_climate"
    assert entry.data["name"] == "Original"


async def test_manage_internal_duplicate_and_new_slot_not_reused(
    hass, enable_custom_integrations, aioclient_mock
):
    hass.states.async_set("climate.one", "heat")
    hass.states.async_set("climate.two", "heat")
    hass.states.async_set("climate.new", "heat")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", slot=0), unit("climate.two", slot="previous-added")],
    )
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Changed", "climate": ["climate.new"]}
    )
    await hass.config_entries.flow.async_configure(flow, {})
    await hass.config_entries.flow.async_configure(flow, {"remove": True})
    result = await hass.config_entries.flow.async_configure(
        flow, {**LIMITS, "climate": "climate.one"}
    )
    assert result["errors"] == {"climate": "duplicate_climate"}
    assert len(entry.data["units"]) == 2
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {**LIMITS, "climate": "climate.new"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["units"][0]["slot"] == 0
    assert entry.data["units"][1]["slot"] not in (0, 1, "previous-added")


def native_states(hass, **profile):
    """Publish profiles only; no service or device is called by these tests."""
    hass.states.async_set(
        "climate.one",
        "heat",
        {
            "supported_features": 1,
            "min_temp": 16,
            "max_temp": 30,
            "target_temp_step": 0.5,
            "temperature": 22,
            **profile,
        },
    )
    hass.states.async_set(
        "sensor.room",
        "21",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )


@pytest.mark.parametrize("step", [0.5, 1])
async def test_native_activation_requires_final_confirmation(
    hass, enable_custom_integrations, aioclient_mock, step
):
    native_states(hass, target_temp_step=step)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one", slot=7)])
    field = next(key for key in result["data_schema"].schema if key == "native_control")
    assert field.default() is False
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Native", "native_control": True}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room", "min_c": 16, "max_c": 28}
    )
    assert result["step_id"] == "native_confirm"
    assert "native_control" not in entry.data
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": False}
    )
    assert result["errors"] == {
        "confirm_other_controllers_disabled": "native_confirmation_required"
    }
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["native_control"] is True
    assert "controller_status" not in entry.data
    assert entry.data["units"][0]["slot"] == 7
    assert "confirm_other_controllers_disabled" not in entry.data


async def test_native_option_absent_on_initial_setup(hass, enable_custom_integrations):
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(flow)
    assert "native_control" not in result["data_schema"].schema
    result = await hass.config_entries.flow.async_init(
        "climatiq", context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["step_id"] == "user"


async def test_native_blocks_fahrenheit(
    hass, enable_custom_integrations, aioclient_mock
):
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    native_states(hass)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    hass.config.units = US_CUSTOMARY_SYSTEM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": URL, "name": "Native", "native_control": True}
    )
    assert result["errors"] == {"native_control": "native_celsius_required"}
    assert "native_control" not in entry.data


@pytest.mark.parametrize(
    ("profile", "room", "sensor_attrs", "sensor_value", "field", "error"),
    [
        ({}, {}, {}, "21", "temperature", "native_external_temperature"),
        (
            {},
            {"temperature": "sensor.room"},
            {"unit_of_measurement": "°F"},
            "70",
            "temperature",
            "native_external_temperature",
        ),
        (
            {},
            {"temperature": "sensor.room"},
            {},
            "unavailable",
            "temperature",
            "native_external_temperature",
        ),
        (
            {},
            {"temperature": "sensor.room"},
            {},
            "nan",
            "temperature",
            "native_external_temperature",
        ),
        (
            {},
            {"temperature": "sensor.room"},
            {"device_class": "humidity"},
            "21",
            "temperature",
            "native_external_temperature",
        ),
        (
            {},
            {"temperature": "sensor.room", "min_c": 15.5},
            {},
            "21",
            "min_c",
            "native_comfort_range",
        ),
        (
            {},
            {"temperature": "sensor.room", "max_c": 28.5},
            {},
            "21",
            "min_c",
            "native_comfort_range",
        ),
        (
            {},
            {"temperature": "sensor.room", "min_c": 23, "max_c": 23},
            {},
            "21",
            "min_c",
            "native_comfort_range",
        ),
        (
            {"target_temp_step": 0.1},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"target_temp_step": None},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"target_temp_step": True},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"supported_features": 2},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"min_temp": None},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"max_temp": float("inf")},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"min_temp": 30},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
        (
            {"temperature_unit": "°F"},
            {"temperature": "sensor.room"},
            {},
            "21",
            "climate",
            "native_device_profile",
        ),
    ],
)
async def test_native_room_guards(
    hass,
    enable_custom_integrations,
    aioclient_mock,
    profile,
    room,
    sensor_attrs,
    sensor_value,
    field,
    error,
):
    native_states(hass, **profile)
    hass.states.async_set(
        "sensor.room",
        sensor_value,
        {"device_class": "temperature", "unit_of_measurement": "°C", **sensor_attrs},
    )
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Native", "native_control": True}
    )
    result = await hass.config_entries.flow.async_configure(flow, {**LIMITS, **room})
    assert result["step_id"] == "room"
    assert result["errors"][field] == error
    assert "native_control" not in entry.data


@pytest.mark.parametrize("change", ["profile", "sensor", "units", "duplicate"])
async def test_native_rechecks_before_commit(
    hass, enable_custom_integrations, aioclient_mock, change
):
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    native_states(hass)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Native", "native_control": True}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room"}
    )
    assert result["step_id"] == "native_confirm"
    if change == "profile":
        native_states(hass, supported_features=0)
    elif change == "sensor":
        hass.states.async_set("sensor.room", "unavailable")
    elif change == "units":
        hass.config.units = US_CUSTOMARY_SYSTEM
    else:
        other = MockConfigEntry(
            domain="climatiq", data={"units": [unit("climate.one")]}
        )
        other.add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": True}
    )
    if change == "duplicate":
        assert result["reason"] == "duplicate_climate"
    else:
        assert result["step_id"] == "native_confirm"
        assert (
            result["errors"]["base"]
            == {
                "profile": "native_device_profile",
                "sensor": "native_external_temperature",
                "units": "native_celsius_required",
            }[change]
        )
    assert "native_control" not in entry.data


async def test_native_disable_does_not_restore_retired_coupling(
    hass, enable_custom_integrations, aioclient_mock
):
    hass.states.async_set("climate.one", "heat")
    hass.states.async_set("sensor.controller", "active")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one")],
        native_control=True,
        controller_status="sensor.controller",
    )
    assert suggested(result)["native_control"] is True
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow,
        {
            "url": URL,
            "name": "External",
            "native_control": False,
        },
    )
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, {})
        assert result["step_id"] == "control_release_confirm"
        assert entry.data["controller_status"] == "sensor.controller"
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["native_control"] is False
    assert "controller_status" not in entry.data


async def test_native_confirmation_after_all_rooms_and_no_service_calls(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    hass.states.async_set(
        "climate.two", "heat", dict(hass.states.get("climate.one").attributes)
    )
    entry, result = await plant(
        hass, aioclient_mock, [unit("climate.one"), unit("climate.two")]
    )
    flow = result["flow_id"]
    with patch.object(type(hass.services), "async_call") as services:
        await hass.config_entries.flow.async_configure(
            flow, {"url": URL, "name": "Native", "native_control": True}
        )
        result = await hass.config_entries.flow.async_configure(
            flow, {"temperature": "sensor.room"}
        )
        assert result["step_id"] == "room"
        assert "native_control" not in entry.data
        result = await hass.config_entries.flow.async_configure(
            flow, {"temperature": "sensor.room"}
        )
        assert result["step_id"] == "native_confirm"
        assert (
            result["description_placeholders"]["climates"] == "climate.one, climate.two"
        )
        assert "native_control" not in entry.data
        services.assert_not_called()


async def test_native_rejects_outdoor_sensor_as_room_source(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow,
        {
            "url": URL,
            "name": "Native",
            "native_control": True,
            "outdoor_temperature": "sensor.room",
        },
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room"}
    )
    assert result["errors"] == {"temperature": "native_external_temperature"}
    assert "native_control" not in entry.data


@pytest.mark.parametrize("reconfigure", [False, True])
async def test_shadow_option_and_missing_sensors(
    hass, enable_custom_integrations, aioclient_mock, reconfigure
):
    native_states(hass)
    hass.states.async_remove("sensor.room")
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    if reconfigure:
        entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
        flow = result["flow_id"]
    else:
        entry = None
        flow = await start(hass)
        result = await hass.config_entries.flow.async_configure(flow)
    marker = next(
        key for key in result["data_schema"].schema if key == "shadow_control"
    )
    assert marker.default() is False
    with patch.object(type(hass.services), "async_call") as services:
        result = await hass.config_entries.flow.async_configure(
            flow,
            {
                **SETUP,
                "climate": [] if reconfigure else SETUP["climate"],
                "shadow_control": True,
            },
        )
        assert result["step_id"] == "room"
        with patch("custom_components.climatiq.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(flow, LIMITS)
            await hass.async_block_till_done()
        services.assert_not_called()
    if entry is None:
        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
    else:
        assert result["reason"] == "reconfigure_successful"
    assert entry.data["shadow_control"] is True
    assert not entry.data.get("native_control")
    assert "controller_status" not in entry.data
    assert entry.data["units"][0]["temperature"] is None
    assert "step_override_c" not in entry.data["units"][0]


async def test_shadow_modes_are_exclusive(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    hass.states.async_set("sensor.controller", "active")
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "url": URL,
            "name": "Shadow",
            "shadow_control": True,
            "native_control": True,
        },
    )
    assert result["errors"] == {"shadow_control": "shadow_controller_conflict"}
    assert "shadow_control" not in entry.data


async def test_setup_has_no_retired_controller_option(hass, enable_custom_integrations):
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(flow)
    assert "controller_status" not in result["data_schema"].schema
    assert "native_control" not in result["data_schema"].schema


@pytest.mark.parametrize("mode", ["native_control", "shadow_control"])
@pytest.mark.parametrize("choice", ["auto", "1.0"])
async def test_control_step_auto_and_whole_degrees(
    hass, enable_custom_integrations, aioclient_mock, mode, choice
):
    native_states(hass)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one", slot=4)])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Control", mode: True}
    )
    request = {"temperature": "sensor.room", "step_override_c": choice}
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, request)
        if mode == "native_control":
            assert result["step_id"] == "native_confirm"
            assert not entry.data.get("native_control")
            result = await hass.config_entries.flow.async_configure(
                flow, {"confirm_other_controllers_disabled": True}
            )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    saved = entry.data["units"][0]
    assert saved["slot"] == 4
    if choice == "1.0":
        assert saved["step_override_c"] == 1.0
        assert type(saved["step_override_c"]) is float
    else:
        assert "step_override_c" not in saved


@pytest.mark.parametrize("choice", [None, "auto"])
async def test_existing_step_override_preserved_or_cleared(
    hass, enable_custom_integrations, aioclient_mock, choice
):
    native_states(hass)
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", slot=2, step_override_c=1.0)],
        shadow_control=True,
    )
    assert suggested(result)["shadow_control"] is True
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Control", "shadow_control": True}
    )
    assert suggested(result)["step_override_c"] == "1.0"
    request = {} if choice is None else {"step_override_c": choice}
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, request)
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    if choice is None:
        assert entry.data["units"][0]["step_override_c"] == 1.0
    else:
        assert "step_override_c" not in entry.data["units"][0]


async def margin_room(hass, aioclient_mock, reconfigure, *, outdoor=None, **saved):
    """Reach the room form without enabling or calling a device controller."""
    native_states(hass)
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    if reconfigure:
        entry, result = await plant(
            hass,
            aioclient_mock,
            [unit("climate.one", slot=4, temperature="sensor.room", **saved)],
        )
        flow = result["flow_id"]
    else:
        entry = None
        flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow,
        {
            **SETUP,
            "climate": [] if reconfigure else SETUP["climate"],
            **({"outdoor_temperature": outdoor} if outdoor else {}),
        },
    )
    assert result["step_id"] == "room"
    return entry, flow, result


async def test_shadow_checks_device_grid(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass, target_temp_step=0.3)
    _, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Shadow", "shadow_control": True}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room"}
    )
    assert result["errors"] == {"step_override_c": "invalid_control_grid"}


@pytest.mark.parametrize("mode", ["native_control", "shadow_control"])
@pytest.mark.parametrize(
    ("profile", "choice"),
    [
        ({"min_temp": 16.5}, "1.0"),
        ({"min_temp": 16.2}, "auto"),
        ({"max_temp": 16.1}, "auto"),
        ({"target_temp_step": None}, "1.0"),
        ({"target_temp_step": 0.1}, "auto"),
        ({"target_temp_step": 0.1}, "1.0"),
        ({"max_temp": float("inf")}, "1.0"),
    ],
)
async def test_both_control_modes_reject_invalid_grids(
    hass, enable_custom_integrations, aioclient_mock, mode, profile, choice
):
    native_states(hass, **profile)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Control", mode: True}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room", "step_override_c": choice}
    )
    assert result["step_id"] == "room"
    assert result["errors"]["step_override_c"] == "invalid_control_grid"
    assert mode not in entry.data


async def test_shadow_accepts_unavailable_external_sensor(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    hass.states.async_set(
        "sensor.room",
        "unavailable",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Shadow", "shadow_control": True}
    )
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"temperature": "sensor.room"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["shadow_control"] is True
    assert entry.data["units"][0]["temperature"] == "sensor.room"


async def test_native_final_confirmation_rechecks_grid_override(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Native", "native_control": True}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room", "step_override_c": "1.0"}
    )
    assert result["step_id"] == "native_confirm"
    native_states(hass, min_temp=16.5)
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": True}
    )
    assert result["reason"] == "invalid_control_grid"
    assert "native_control" not in entry.data


async def test_retired_entry_stays_intact_and_allows_new_system(
    hass, enable_custom_integrations, aioclient_mock
):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    old = {
        "devices": ["climate.one"],
        "targets": {"climate.one": 21},
        "device_temp_sensors": {},
    }
    entry = MockConfigEntry(domain="climatiq", title="Old", data=old.copy())
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    result = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["reason"] == "legacy_entry"
    assert dict(entry.data) == old
    native_states(hass)
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    key = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        key, {**SETUP, "shadow_control": True}
    )
    assert result["step_id"] == "room"


@pytest.mark.parametrize("reconfigure", [False, True])
@pytest.mark.parametrize("reference", [20.0, 22.0, 22.25])
async def test_optional_plant_metrics(
    hass, enable_custom_integrations, aioclient_mock, reconfigure, reference
):
    native_states(hass)
    hass.states.async_set(
        "sensor.energy",
        "123",
        {
            "device_class": "energy",
            "state_class": "total_increasing",
            "unit_of_measurement": "kWh",
        },
    )
    hass.states.async_set(
        "sensor.power", "1.5", {"device_class": "power", "unit_of_measurement": "kW"}
    )
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    if reconfigure:
        entry, result = await plant(
            hass,
            aioclient_mock,
            [unit("climate.one", slot=3)],
            shadow_control=True,
            reference_c=22.0,
        )
        flow = result["flow_id"]
        assert suggested(result)["shadow_control"] is True
        assert suggested(result)["reference_c"] == 22.0
    else:
        entry = None
        flow = await start(hass)
    request = {
        **SETUP,
        "climate": [] if reconfigure else ["climate.one"],
        "shadow_control": True,
        "energy_sensor": "sensor.energy",
        "power_sensor": "sensor.power",
        "reference_c": reference,
    }
    result = await hass.config_entries.flow.async_configure(flow, request)
    assert result["step_id"] == "room"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, LIMITS)
        await hass.async_block_till_done()
    entry = entry or result["result"]
    assert entry.data["energy_sensor"] == "sensor.energy"
    assert entry.data["power_sensor"] == "sensor.power"
    assert entry.data["reference_c"] == reference
    assert type(entry.data["reference_c"]) is float
    assert entry.data["shadow_control"] is True


async def test_clear_metrics_and_legacy_defaults(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", slot=8)],
        energy_sensor="sensor.removed_energy",
        power_sensor="sensor.removed_power",
        reference_c=22.0,
    )
    flow = result["flow_id"]
    assert suggested(result)["energy_sensor"] == "sensor.removed_energy"
    assert suggested(result)["power_sensor"] == "sensor.removed_power"
    await hass.config_entries.flow.async_configure(flow, {"url": URL, "name": "Clear"})
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, LIMITS)
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["energy_sensor"] is None
    assert entry.data["power_sensor"] is None
    assert entry.data["reference_c"] == 22.0
    assert entry.data["units"][0]["slot"] == 8
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(flow)
    marker = next(key for key in result["data_schema"].schema if key == "reference_c")
    assert marker.default() == 20.0
    assert result["data_schema"].schema[marker].config["step"] == "any"


@pytest.mark.parametrize(
    ("kind", "unit_name"),
    [
        ("energy", "Wh"),
        ("energy", "kWh"),
        ("energy", "MWh"),
        ("power", "W"),
        ("power", "kW"),
        ("power", "MW"),
    ],
)
async def test_metric_units_and_unavailable_sources(hass, kind, unit_name):
    from custom_components.climatiq.config_flow import ClimatIQConfigFlow

    flow = ClimatIQConfigFlow()
    flow.hass = hass
    attrs = {
        "device_class": kind,
        "unit_of_measurement": unit_name,
        "state_class": "total",
    }
    hass.states.async_set("sensor.meter", "100", attrs)
    assert flow._metric_sensor_error("sensor.meter", kind) is None
    hass.states.async_set("sensor.meter", "unavailable", {"device_class": kind})
    assert flow._metric_sensor_error("sensor.meter", kind) is None


@pytest.mark.parametrize(
    ("kind", "attrs"),
    [
        (
            "energy",
            {
                "device_class": "power",
                "unit_of_measurement": "kWh",
                "state_class": "total",
            },
        ),
        (
            "energy",
            {
                "device_class": "energy",
                "unit_of_measurement": "W",
                "state_class": "total",
            },
        ),
        (
            "energy",
            {
                "device_class": "energy",
                "unit_of_measurement": "kWh",
                "state_class": "measurement",
            },
        ),
        ("power", {"device_class": "power", "unit_of_measurement": "VA"}),
        ("power", {"device_class": "energy", "unit_of_measurement": "W"}),
    ],
)
async def test_invalid_metric_inputs_are_form_errors(
    hass, enable_custom_integrations, aioclient_mock, kind, attrs
):
    native_states(hass)
    hass.states.async_set("sensor.meter", "100", attrs)
    flow = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow, {**SETUP, f"{kind}_sensor": "sensor.meter"}
    )
    assert result["errors"] == {f"{kind}_sensor": f"invalid_{kind}_sensor"}


@pytest.mark.parametrize("kind", ["energy", "power"])
async def test_derived_metric_inputs_rejected_after_rename(
    hass, enable_custom_integrations, aioclient_mock, kind
):
    registry = entity_registry.async_get(hass)
    entity = registry.async_get_or_create(
        "sensor",
        "climatiq",
        f"derived_{kind}",
        suggested_object_id=f"derived_{kind}",
        original_device_class=kind,
    )
    registry.async_update_entity(entity.entity_id, new_entity_id="sensor.renamed_meter")
    # Registry ownership rejects our output even without a current state.
    from custom_components.climatiq.config_flow import ClimatIQConfigFlow

    flow = ClimatIQConfigFlow()
    flow.hass = hass
    assert (
        flow._metric_sensor_error("sensor.renamed_meter", kind)
        == "derived_metric_input"
    )
    hass.states.async_set(
        "sensor.unregistered_derived",
        "1",
        {
            "device_class": kind,
            "unit_of_measurement": "kWh",
            "state_class": "total",
            "climatiq_system": "plant",
        },
    )
    assert (
        flow._metric_sensor_error("sensor.unregistered_derived", kind)
        == "derived_metric_input"
    )


@pytest.mark.parametrize(
    "reference", [float("nan"), float("inf"), -float("inf"), 4.9, 35.1]
)
async def test_reference_c_rejected_without_writes(
    hass, enable_custom_integrations, aioclient_mock, reference
):
    from custom_components.climatiq.config_flow import ClimatIQConfigFlow

    native_states(hass)
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = ClimatIQConfigFlow()
    flow.hass = hass
    flow.handler = "climatiq"
    flow._existing = entry
    # Direct call exercises finite validation even when the frontend rejects a range.
    result = await flow.async_step_user(
        {"url": URL, "name": "Invalid", "reference_c": reference}
    )
    assert result["errors"] == {"reference_c": "invalid_reference_c"}
    assert "reference_c" not in entry.data


async def test_extended_observations_and_room_humidity(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass)
    sources = {
        "ventilation_flow": "sensor.flow",
        "supply_temperature": "sensor.supply",
        "extract_temperature": "sensor.extract",
        "compressor_running": "binary_sensor.running",
        "compressor_frequency": "sensor.frequency",
        "defrost_active": "binary_sensor.defrost",
        "short_cycle_minutes": 8,
    }
    for source, kind, uom in [
        ("flow", "volume_flow_rate", "m³/h"),
        ("frequency", "frequency", "Hz"),
        ("supply", "temperature", "°C"),
        ("extract", "temperature", "°C"),
        ("indoor_rh", "humidity", "%"),
    ]:
        hass.states.async_set(
            f"sensor.{source}", "23", {"device_class": kind, "unit_of_measurement": uom}
        )
    hass.states.async_set("binary_sensor.running", "off")
    hass.states.async_set("binary_sensor.defrost", "off")
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    key = await start(hass)
    for field, value, error in [
        ("compressor_running", "binary_sensor.defrost", "duplicate_observation"),
        ("compressor_running", "binary_sensor.missing", "invalid_observation"),
        ("ventilation_flow", "sensor.indoor_rh", "invalid_observation"),
        ("short_cycle_minutes", 3.5, "invalid_cycle_duration"),
    ]:
        result = await hass.config_entries.flow.async_configure(
            key, {**SETUP, "observations": {**sources, field: value}}
        )
        assert result["errors"] == {"base": error}
    result = await hass.config_entries.flow.async_configure(
        key, {**SETUP, "observations": sources}
    )
    assert result["step_id"] == "room"
    result = await hass.config_entries.flow.async_configure(
        key, {**LIMITS, "humidity": "sensor.supply"}
    )
    assert result["errors"]["humidity"] == "invalid_sensor"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            key, {**LIMITS, "humidity": "sensor.indoor_rh"}
        )
        await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data["units"][0]["humidity"] == "sensor.indoor_rh"
    assert all(entry.data[k] == v for k, v in sources.items())
    flow = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    section_schema = flow["data_schema"].schema["observations"].schema
    assert suggested({"data_schema": section_schema}) == sources
    key = flow["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        key, {**SETUP, "climate": [], "observations": {}}
    )
    assert suggested(result)["humidity"] == "sensor.indoor_rh"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        await hass.config_entries.flow.async_configure(key, LIMITS)
        await hass.async_block_till_done()
    assert "humidity" not in entry.data["units"][0]
    assert entry.data["short_cycle_minutes"] == 10
    assert not any(entry.data[k] for k in sources if k != "short_cycle_minutes")


@pytest.mark.parametrize("saved_native", [False, True])
@pytest.mark.parametrize("requested_native", [False, True])
async def test_retired_veto_requires_explicit_reconfiguration_release(
    hass, enable_custom_integrations, aioclient_mock, saved_native, requested_native
):
    native_states(hass)
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one")],
        controller_status="sensor.retired",
        native_control=saved_native,
    )
    flow = result["flow_id"]
    assert "controller_status" not in result["data_schema"].schema
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Release", "native_control": requested_native}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"temperature": "sensor.room", "min_c": 20, "max_c": 23}
    )
    assert result["step_id"] == (
        "native_confirm" if requested_native else "control_release_confirm"
    )
    assert entry.data["controller_status"] == "sensor.retired"
    assert entry.data["native_control"] is saved_native
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": False}
    )
    assert result["errors"] == {
        "confirm_other_controllers_disabled": "native_confirmation_required"
    }
    assert entry.data["controller_status"] == "sensor.retired"
    assert entry.data["native_control"] is saved_native
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert "controller_status" not in entry.data
    assert entry.data["native_control"] is requested_native


async def quick_entry(hass, aioclient_mock, count=1, **extra):
    native_states(hass, hvac_modes=["heat", "off"])
    attrs = dict(hass.states.get("climate.one").attributes)
    units = []
    for index in range(count):
        entity = "climate.one" if index == 0 else f"climate.unit_{index}"
        hass.states.async_set(entity, "heat", attrs)
        units.append(
            unit(entity, temperature="sensor.room", slot=index, retained="yes")
        )
    entry, result = await plant(
        hass, aioclient_mock, units, shadow_control=True, **extra
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": URL, "name": "Ignored", "control_only": True}
    )
    assert result["step_id"] == "control_mode"
    return entry, result


async def test_quick_mode_real_reload_and_rollback_preserve_five_units(
    hass, enable_custom_integrations, aioclient_mock
):
    from app.control import control

    entry, result = await quick_entry(hass, aioclient_mock, count=5)
    original = deepcopy(dict(entry.data))
    writes = []

    async def record_write(call):
        writes.append(call.data)

    hass.services.async_register("climate", "set_temperature", record_write)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {"service": "climatiq", "api": 1}
        if path == "assess":
            return {"comfort": ["within"] * 5, "defrost_per_hour": None}
        assert path == "control"
        return control(payload)

    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.native is None
        flow = result["flow_id"]
        await choose_native(hass, flow)
        result = await hass.config_entries.flow.async_configure(flow, {})
        assert result["step_id"] == "native_confirm"
        assert entry.data == original
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
        assert result["reason"] == "reconfigure_successful"
        assert entry.runtime_data.native is not None
        assert entry.data["native_control"] and not entry.data["shadow_control"]
        assert entry.data["units"] == original["units"]
        assert entry.data["name"] == original["name"]
        assert entry.data["automatic_heat"] == []
        result = await hass.config_entries.flow.async_init(
            "climatiq",
            context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            },
        )
        flow = result["flow_id"]
        await hass.config_entries.flow.async_configure(
            flow, {"url": URL, "name": "Ignored", "control_only": True}
        )
        result = await hass.config_entries.flow.async_configure(
            flow, {"mode": "shadow", "confirm_mode_change": True}
        )
        await hass.async_block_till_done()
        assert result["reason"] == "reconfigure_successful"
        assert entry.runtime_data.native is None
        assert entry.data["shadow_control"] and not entry.data["native_control"]
        assert entry.data["units"] == original["units"]
        assert writes == []


async def test_quick_switch_needs_confirmation_and_final_enable_signal(
    hass, enable_custom_integrations, aioclient_mock
):
    hass.states.async_set("input_boolean.enable", "on")
    entry, result = await quick_entry(
        hass, aioclient_mock, control_enable="input_boolean.enable"
    )
    original = deepcopy(dict(entry.data))
    assert suggested(result)["control_enable"] == "input_boolean.enable"
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow, {"mode": "native", "confirm_mode_change": False}
    )
    assert result["errors"]["confirm_mode_change"] == "mode_confirmation_required"
    await choose_native(hass, flow, control_enable="input_boolean.enable")
    result = await hass.config_entries.flow.async_configure(flow, {})
    assert result["step_id"] == "native_confirm"
    hass.states.async_set("input_boolean.enable", "off")
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": True}
    )
    assert result["errors"]["base"] == "control_enable_off"
    assert entry.data == original
    hass.states.async_set("input_boolean.enable", "on")
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["control_enable"] == "input_boolean.enable"


async def test_quick_native_conflict_appearing_at_last_submit_blocks_save(
    hass, enable_custom_integrations, aioclient_mock
):
    entry, result = await quick_entry(hass, aioclient_mock)
    original = deepcopy(dict(entry.data))
    flow = result["flow_id"]
    await choose_native(hass, flow)
    result = await hass.config_entries.flow.async_configure(flow, {})
    assert result["step_id"] == "native_confirm"
    hass.states.async_set(
        "sensor.previous_controller", "versuch", {"managed_heads": ["one"]}
    )
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": True}
    )
    assert result["errors"]["base"] == "native_controller_conflict"
    assert entry.data == original
    assert (
        result["description_placeholders"]["controller"] == "sensor.previous_controller"
    )


async def test_automatic_heat_capability_required_for_nonempty_list(
    hass, enable_custom_integrations, aioclient_mock
):
    from unittest.mock import AsyncMock

    entry, result = await quick_entry(hass, aioclient_mock)
    original = deepcopy(dict(entry.data))
    await choose_native(hass, result["flow_id"])
    flow = result["flow_id"]
    with patch(
        "custom_components.climatiq.config_flow.check_backend", new_callable=AsyncMock
    ) as check:
        check.side_effect = api.BackendError
        result = await hass.config_entries.flow.async_configure(
            flow,
            {
                "allow_stop": False,
                "automatic_devices": ["climate.one"],
            },
        )
        check.assert_awaited_with(hass, URL, require_heat_start=True)
    assert result["errors"]["base"] == "heat_start_not_supported"
    assert entry.data == original


async def test_automatic_heat_shadow_choices_ignore_disconnected_but_respect_old_pauses(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass, hvac_modes=["heat", "off"])
    attrs = dict(hass.states.get("climate.one").attributes)
    hass.states.async_set("climate.other", "off", attrs)
    hass.states.async_set(
        "sensor.own",
        "within",
        {"climate_entity": "climate.one", "automation_state": "disconnected"},
    )
    hass.states.async_set(
        "sensor.old",
        "wartung",
        {
            "managed_heads": ["other"],
            "paused_heads": {"other": "2099-01-01T00:00:00Z"},
            "excluded_heads": {},
        },
    )
    entry, result = await plant(
        hass,
        aioclient_mock,
        [
            unit("climate.one", temperature="sensor.room"),
            unit("climate.other", temperature="sensor.room"),
        ],
        shadow_control=True,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": URL, "name": "Ignored", "control_only": True}
    )
    result = await choose_native(hass, result["flow_id"])
    field = result["data_schema"].schema["automatic_devices"]
    assert field.config["include_entities"] == ["climate.one"]
    assert suggested(result)["automatic_devices"] == []


async def test_automatic_heat_pause_added_before_final_confirmation_blocks_save(
    hass, enable_custom_integrations, aioclient_mock
):
    from unittest.mock import AsyncMock

    entry, result = await quick_entry(hass, aioclient_mock)
    original = deepcopy(dict(entry.data))
    await choose_native(hass, result["flow_id"])
    flow = result["flow_id"]
    with patch(
        "custom_components.climatiq.config_flow.check_backend", new_callable=AsyncMock
    ) as check:
        result = await hass.config_entries.flow.async_configure(
            flow,
            {
                "allow_stop": False,
                "automatic_devices": ["climate.one"],
            },
        )
        assert result["step_id"] == "native_confirm"
        check.assert_awaited_with(hass, URL, require_heat_start=True)
        hass.states.async_set(
            "sensor.own",
            "within",
            {
                "climate_entity": "climate.one",
                "automation_state": "paused",
                "pause_until": (dt_util.utcnow() + timedelta(hours=1)).isoformat(),
            },
        )
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
    assert result["errors"]["base"] == "invalid_automatic_heat"
    assert entry.data == original


async def test_quick_shadow_preserves_enable_and_requires_old_veto_release(
    hass, enable_custom_integrations, aioclient_mock
):
    hass.states.async_set("binary_sensor.enable", "off")
    entry, result = await quick_entry(
        hass,
        aioclient_mock,
        controller_status="sensor.retired",
        control_enable="binary_sensor.enable",
    )
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow,
        {
            "control_enable": "binary_sensor.enable",
            "mode": "shadow",
            "confirm_mode_change": True,
        },
    )
    assert result["step_id"] == "control_release_confirm"
    assert entry.data["controller_status"] == "sensor.retired"
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": False}
    )
    assert "controller_status" in entry.data
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert "controller_status" not in entry.data
    assert entry.data["control_enable"] == "binary_sensor.enable"


async def test_quick_automatic_heat_duplicates_and_foreign_ids_never_saved(
    hass, enable_custom_integrations, aioclient_mock
):
    from homeassistant.data_entry_flow import InvalidData

    entry, result = await quick_entry(hass, aioclient_mock)
    original = deepcopy(dict(entry.data))
    await choose_native(hass, result["flow_id"])
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow,
        {
            "automatic_devices": ["climate.one", "climate.one"],
        },
    )
    assert result["errors"]["automatic_devices"] == "invalid_automatic_heat"
    hass.states.async_set(
        "climate.foreign", "off", dict(hass.states.get("climate.one").attributes)
    )
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            flow,
            {
                "automatic_devices": ["climate.foreign"],
            },
        )
    assert entry.data == original


async def test_automatic_heat_saved_only_for_selected_units(
    hass, enable_custom_integrations, aioclient_mock
):
    from unittest.mock import AsyncMock

    entry, result = await quick_entry(hass, aioclient_mock, count=2)
    await choose_native(hass, result["flow_id"])
    with (
        patch(
            "custom_components.climatiq.config_flow.check_backend",
            new_callable=AsyncMock,
        ) as check,
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "allow_stop": False,
                "automatic_devices": ["climate.unit_1"],
            },
        )
        assert result["step_id"] == "native_confirm"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
        check.assert_awaited_with(hass, URL, require_heat_start=True)
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["automatic_heat"] == ["climate.unit_1"]
    assert entry.data["native_control"] and not entry.data["shadow_control"]


async def test_device_selection_main_switch_with_preselected_actions(
    hass, enable_custom_integrations, aioclient_mock
):
    from unittest.mock import AsyncMock

    entry, result = await quick_entry(hass, aioclient_mock, count=2)
    original = deepcopy(dict(entry.data))
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure

    async def reopen():
        result = await hass.config_entries.flow.async_init(
            "climatiq",
            context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            },
        )
        await configure(
            result["flow_id"], {"url": URL, "name": "Ignored", "control_only": True}
        )
        return await choose_native(hass, result["flow_id"])

    with (
        patch(
            "custom_components.climatiq.config_flow.check_backend",
            new_callable=AsyncMock,
        ),
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
        patch("custom_components.climatiq.async_unload_entry", return_value=True),
    ):
        result = await choose_native(hass, flow)
        schema = result["data_schema"].schema
        assert {"automatic_devices", "allow_start", "allow_stop"} <= set(schema)
        assert schema["automatic_devices"].config["include_entities"] == [
            "climate.one",
            "climate.unit_1",
        ]
        assert suggested(result)["allow_start"] is True
        assert suggested(result)["allow_stop"] is True
        result = await configure(flow, {"automatic_devices": ["climate.one"]})
        assert result["step_id"] == "native_confirm"
        assert "automatic_selection" not in result["data_schema"].schema
        assert result["description_placeholders"]["stops"] == "climate.one"
        result = await configure(flow, {"confirm_other_controllers_disabled": False})
        assert entry.data == original
        result = await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
        assert result["reason"] == "reconfigure_successful"
        assert entry.data["automatic_heat"] == ["climate.one"]
        assert entry.data["automatic_selection"] == ["climate.one"]

        result = await reopen()
        flow = result["flow_id"]
        assert suggested(result)["automatic_devices"] == ["climate.one"]
        assert suggested(result)["allow_start"] is True
        assert suggested(result)["allow_stop"] is True
        # Switching off without a restart permission could leave a room cold.
        result = await configure(
            flow,
            {
                "automatic_devices": ["climate.one"],
                "allow_start": False,
                "allow_stop": True,
            },
        )
        assert result["errors"] == {"allow_stop": "stop_requires_start"}
        result = await configure(
            flow,
            {
                "automatic_devices": ["climate.one", "climate.unit_1"],
                "allow_stop": False,
            },
        )
        assert result["description_placeholders"]["stops"] == "—"
        await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
        assert entry.data["automatic_heat"] == ["climate.one", "climate.unit_1"]
        assert entry.data["automatic_selection"] == []

        result = await reopen()
        flow = result["flow_id"]
        assert suggested(result)["automatic_devices"] == [
            "climate.one",
            "climate.unit_1",
        ]
        assert suggested(result)["allow_stop"] is False
        await configure(
            flow,
            {
                "automatic_devices": ["climate.one"],
                "allow_start": False,
                "allow_stop": False,
            },
        )
        await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
    assert entry.data["automatic_heat"] == entry.data["automatic_selection"] == []


@pytest.mark.parametrize("has_selection", [True, False])
async def test_device_selection_keeps_legacy_split_permissions(
    hass, enable_custom_integrations, aioclient_mock, has_selection
):
    native_states(hass, hvac_modes=["heat", "off"])
    attrs = dict(hass.states.get("climate.one").attributes)
    hass.states.async_set("climate.two", "heat", attrs)
    entry, result = await plant(
        hass,
        aioclient_mock,
        [
            unit("climate.one", temperature="sensor.room"),
            unit("climate.two", temperature="sensor.room", slot=1),
        ],
        native_control=True,
        automatic_heat=["climate.one", "climate.two"],
        **({"automatic_selection": ["climate.two"]} if has_selection else {}),
    )
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    await configure(flow, {"url": URL, "name": "Ignored", "control_only": True})
    result = await choose_native(hass, flow)
    # Ticked only when every device already has it: never widen silently.
    assert suggested(result) == {
        "automatic_devices": ["climate.one", "climate.two"],
        "allow_start": True,
        "allow_stop": False,
    }
    with (
        patch("custom_components.climatiq.config_flow.check_backend"),
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
    ):
        result = await configure(flow, suggested(result))
        assert result["step_id"] == "native_confirm"
        await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
    assert entry.data["automatic_heat"] == ["climate.one", "climate.two"]
    assert entry.data["automatic_selection"] == (
        ["climate.two"] if has_selection else []
    )


async def test_device_selection_empty_list_ignores_actions(
    hass, enable_custom_integrations, aioclient_mock
):
    entry, result = await quick_entry(
        hass,
        aioclient_mock,
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
    )
    flow = result["flow_id"]
    await choose_native(hass, flow)
    with (
        patch("custom_components.climatiq.config_flow.check_backend"),
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow,
            {"automatic_devices": [], "allow_start": False, "allow_stop": True},
        )
        assert result["step_id"] == "native_confirm"
        await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert entry.data["automatic_heat"] == entry.data["automatic_selection"] == []


async def test_regular_reconfigure_removes_renamed_automatic_ids_preserves_enable(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass, hvac_modes=["heat", "off"])
    attrs = dict(hass.states.get("climate.one").attributes)
    hass.states.async_set("climate.renamed", "heat", attrs)
    hass.states.async_set("input_boolean.enable", "off")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", temperature="sensor.room")],
        automatic_heat=["climate.one"],
        control_enable="input_boolean.enable",
    )
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Keep configuration"}
    )
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"climate": "climate.renamed", "temperature": "sensor.room"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["automatic_heat"] == []
    assert entry.data["control_enable"] == "input_boolean.enable"
    assert entry.data["units"][0]["climate"] == "climate.renamed"


@pytest.mark.parametrize("hvac_modes", [[], ["heat"], ["off"], ["cool", "off"]])
async def test_quick_automatic_heat_requires_heat_and_off_modes(
    hass, enable_custom_integrations, aioclient_mock, hvac_modes
):
    native_states(hass, hvac_modes=hvac_modes)
    entry, result = await plant(
        hass, aioclient_mock, [unit("climate.one", temperature="sensor.room")]
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": URL, "name": "Quick", "control_only": True}
    )
    result = await choose_native(hass, result["flow_id"])
    assert (
        result["data_schema"].schema["automatic_devices"].config["include_entities"]
        == []
    )


async def test_quick_native_retains_legacy_veto_until_explicit_confirmation(
    hass, enable_custom_integrations, aioclient_mock
):
    entry, result = await quick_entry(
        hass, aioclient_mock, controller_status="sensor.retired"
    )
    flow = result["flow_id"]
    await choose_native(hass, flow)
    result = await hass.config_entries.flow.async_configure(flow, {})
    assert result["step_id"] == "native_confirm"
    assert entry.data["controller_status"] == "sensor.retired"
    result = await hass.config_entries.flow.async_configure(
        flow, {"confirm_other_controllers_disabled": False}
    )
    assert entry.data["controller_status"] == "sensor.retired"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert "controller_status" not in entry.data


async def test_quick_stop_even_when_planner_and_unit_are_unavailable(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass, hvac_modes=["heat", "off"])
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", temperature="sensor.room")],
        native_control=True,
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
        control_enable="input_boolean.missing",
    )
    hass.states.async_set("climate.one", "unavailable")
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Ignored", "control_only": True}
    )
    with (
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
        patch(
            "custom_components.climatiq.config_flow.check_backend",
            side_effect=AssertionError,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow,
            {
                "control_enable": "input_boolean.missing",
                "mode": "shadow",
                "confirm_mode_change": True,
            },
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["shadow_control"] and not entry.data["native_control"]
    assert entry.data["automatic_heat"] == []
    assert entry.data["automatic_selection"] == []
    assert entry.data["control_enable"] == "input_boolean.missing"


@pytest.mark.parametrize("path", ["monitor", "shadow", "quick", "release", "stop"])
async def test_non_native_revokes_starts(
    hass, enable_custom_integrations, aioclient_mock, path
):
    native_states(hass, hvac_modes=["heat", "off"])
    hass.states.async_set("input_boolean.enable", "on")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", temperature="sensor.room")],
        native_control=path != "quick",
        shadow_control=path == "quick",
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
        control_enable="input_boolean.enable",
        **({"controller_status": "sensor.old"} if path == "release" else {}),
    )
    flow = result["flow_id"]
    quick = path in ("quick", "release", "stop")
    configure = hass.config_entries.flow.async_configure
    await configure(
        flow,
        {
            "url": URL,
            "name": "Original",
            "control_only": quick,
            "shadow_control": path == "shadow",
        },
    )
    with (
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
        patch("custom_components.climatiq.config_flow.check_backend"),
    ):
        result = await configure(
            flow,
            {"mode": "shadow", "confirm_mode_change": True}
            if quick
            else {"climate": "climate.one", "temperature": "sensor.room"},
        )
        if path == "release":
            assert result["step_id"] == "control_release_confirm"
            result = await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["automatic_heat"] == entry.data["automatic_selection"] == []
    assert entry.data.get("control_enable") == (
        None if quick else "input_boolean.enable"
    )


async def test_starts_only_offered_after_native_choice(
    hass, enable_custom_integrations, aioclient_mock
):
    _, result = await quick_entry(
        hass,
        aioclient_mock,
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
    )
    assert "automatic_devices" not in result["data_schema"].schema
    result = await choose_native(hass, result["flow_id"])
    assert suggested(result)["automatic_devices"] == []
    with patch("custom_components.climatiq.config_flow.check_backend"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"automatic_devices": ["climate.one"]}
        )
    assert result["step_id"] == "native_confirm"
    assert result["description_placeholders"]["stops"] == "climate.one"


async def choose_native(hass, flow, **values):
    result = await hass.config_entries.flow.async_configure(
        flow, {"mode": "native", "confirm_mode_change": True, **values}
    )
    assert result["step_id"] == "native_start"
    return result


async def test_clear_native_selectors(hass, enable_custom_integrations, aioclient_mock):
    native_states(hass, hvac_modes=["heat", "off"])
    hass.states.async_set("input_boolean.enable", "off")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", temperature="sensor.room")],
        native_control=True,
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
        control_enable="input_boolean.enable",
    )
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    result = await configure(
        flow, {"url": URL, "name": "Original", "control_only": True}
    )
    assert suggested(result)["control_enable"] == "input_boolean.enable"
    result = await choose_native(hass, flow)
    assert suggested(result)["automatic_devices"] == ["climate.one"]
    result = await configure(flow, {})
    assert result["step_id"] == "native_confirm"
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert "control_enable" not in entry.data
    assert entry.data["automatic_heat"] == entry.data["automatic_selection"] == []


def test_flow_reason_translations():
    import ast

    root = Path(__file__).resolve().parents[1] / "custom_components" / "climatiq"
    tree = ast.parse((root / "config_flow.py").read_text())
    reasons = {
        "abort": {"reconfigure_successful"},
        "error": {"invalid_energy_sensor", "invalid_power_sensor"},
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "async_abort"
        ):
            reasons["abort"].add(
                next(k.value.value for k in node.keywords if k.arg == "reason")
            )
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Subscript) and getattr(t.value, "id", None) == "errors"
            for t in node.targets
        ):
            for value in ast.walk(node.value):
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    reasons["error"].add(value.value)
        if (
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            reasons["error"].add(node.value.value)
    for path in [root / "strings.json", *(root / "translations").glob("*.json")]:
        config = json.loads(path.read_text())["config"]
        for section, keys in reasons.items():
            assert not (
                missing := {key for key in keys if not config[section].get(key)}
            ), (path, section, missing)


@pytest.mark.parametrize("previous", ["shadow", "monitor", "both", "native"])
async def test_full_native_starts_require_previous_native(
    hass, enable_custom_integrations, aioclient_mock, previous
):
    native_states(hass, hvac_modes=["heat", "off"])
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", temperature="sensor.room")],
        native_control=previous in ("native", "both"),
        shadow_control=previous in ("shadow", "both"),
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
    )
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    expected = ["climate.one"] if previous == "native" else []
    with (
        patch("custom_components.climatiq.config_flow.check_backend"),
        patch("custom_components.climatiq.async_setup_entry", return_value=True),
    ):
        await configure(flow, {"url": URL, "name": "Original", "native_control": True})
        result = await configure(flow, {"temperature": "sensor.room", **LIMITS})
        assert result["step_id"] == "native_confirm"
        assert result["description_placeholders"]["starts"] == (
            ", ".join(expected) or "—"
        )
        assert "automatic_selection" not in result["data_schema"].schema
        assert result["description_placeholders"]["stops"] == (
            ", ".join(expected) or "—"
        )
        result = await configure(
            flow, {**suggested(result), "confirm_other_controllers_disabled": True}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["automatic_heat"] == entry.data["automatic_selection"] == expected


@pytest.mark.parametrize("kind", ["switch", "preset", "fan_mode", "none"])
async def test_device_quiet_flow(
    hass, enable_custom_integrations, aioclient_mock, kind
):
    from homeassistant.helpers import device_registry
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    flow = await start(hass)
    attrs = {"current_temperature": 21}
    if kind == "switch":
        registry = entity_registry.async_get(hass)
        owner = MockConfigEntry(domain="demo")
        owner.add_to_hass(hass)
        device = device_registry.async_get(hass).async_get_or_create(
            config_entry_id=owner.entry_id, identifiers={("demo", "one")}
        )
        for domain, name in (("climate", "one"), ("switch", "silent")):
            registry.async_get_or_create(
                domain, "demo", name, suggested_object_id=name, device_id=device.id
            )
        hass.states.async_set("switch.silent", "off")
    elif kind != "none":
        attrs["preset_modes" if kind == "preset" else "fan_modes"] = ["none", "Sleep"]
    hass.states.async_set("climate.one", "heat", attrs)
    hass.states.async_set("input_boolean.override", "off")
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    aioclient_mock.post(
        URL + "/v1/assess", json={"comfort": ["within"], "defrost_per_hour": None}
    )
    configure = hass.config_entries.flow.async_configure
    values = suggested(await configure(flow, SETUP))
    assert values["quiet_kind"] == kind
    if kind == "switch":
        assert values["quiet_entity"] == "switch.silent"
    elif kind != "none":
        assert values["quiet_label"] == "Sleep"
    result = await configure(
        flow,
        {**LIMITS, "quiet_kind": "switch", "quiet_entity": "input_boolean.override"},
    )
    await hass.async_block_till_done()
    entry = result["result"]
    result = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    flow = result["flow_id"]
    result = await configure(flow, {"url": URL, "name": "Test"})
    assert suggested(result)["quiet_entity"] == "input_boolean.override"
    result = await configure(
        flow, {**LIMITS, "quiet_kind": "preset", "quiet_label": "missing"}
    )
    assert result["errors"]["quiet_label"] == "invalid_quiet"
    await configure(flow, {**LIMITS, "quiet_kind": "none"})
    await hass.async_block_till_done()
    assert "quiet_control" not in entry.data["units"][0]


@pytest.mark.parametrize("opt_in", [False, True])
async def test_review_quiet_existing_rooms(
    hass, enable_custom_integrations, aioclient_mock, opt_in
):
    rooms = ["wohnzimmer", "wohnzimmer_oben"]
    for room in rooms:
        name = room.replace("_", " ").title()
        hass.states.async_set("climate.ac_" + room, "heat", {"friendly_name": name})
        hass.states.async_set(
            f"switch.ac_{room}_quiet", "off", {"friendly_name": name + " Quiet"}
        )
    entry, result = await plant(
        hass, aioclient_mock, [unit("climate.ac_" + room) for room in rooms]
    )
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    form = await configure(flow, {"url": URL, "name": "Original"})
    for room in rooms:
        fields = suggested(form)
        assert fields["quiet_entity"] == f"switch.ac_{room}_quiet"
        assert fields["quiet_kind"] == "none"
        assert all("quiet_control" not in u for u in entry.data["units"])
        if opt_in:
            fields["quiet_kind"] = "switch"
        form = await configure(flow, fields)
    assert form["reason"] == "reconfigure_successful"
    for room, saved in zip(rooms, entry.data["units"], strict=True):
        if opt_in:
            assert saved["quiet_control"] == {
                "kind": "switch",
                "entity": f"switch.ac_{room}_quiet",
            }
        else:
            assert "quiet_control" not in saved


async def test_review_quiet_existing_preset(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass, preset_modes=["none", "sleep"])
    entry, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    form = await configure(flow, {"url": URL, "name": "Original"})
    fields = suggested(form)
    assert fields["quiet_label"] == "sleep"
    assert fields["quiet_kind"] == "none"
    await configure(flow, {**fields, "quiet_kind": "preset"})
    assert entry.data["units"][0]["quiet_control"] == {
        "kind": "preset",
        "label": "sleep",
    }


async def test_review_quiet_name_boundary(hass, enable_custom_integrations):
    from custom_components.climatiq.quiet import suggest

    hass.states.async_set("climate.ac", "heat", {"friendly_name": "Wohnzimmer"})
    hass.states.async_set(
        "switch.first", "off", {"friendly_name": "Wohnzimmer Oben Quiet"}
    )
    assert not suggest(hass, "climate.ac")
    hass.states.async_set("switch.second", "off", {"friendly_name": "Wohnzimmer Leise"})
    assert suggest(hass, "climate.ac")["entity"] == "switch.second"
    hass.states.async_set("switch.third", "off", {"friendly_name": "Wohnzimmer Silent"})
    assert not suggest(hass, "climate.ac")


@pytest.mark.parametrize("hint", ["friendly", "translation", None])
async def test_review_quiet_same_device(hass, enable_custom_integrations, hint):
    from homeassistant.helpers import device_registry
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.climatiq.quiet import suggest

    owner = MockConfigEntry(domain="demo")
    owner.add_to_hass(hass)
    device = device_registry.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("demo", "one")}
    )
    registry = entity_registry.async_get(hass)
    for name in ("ac_room", "a_quiet", "ac_room_quiet", "ac_room_quiet_mode"):
        domain = "climate" if name == "ac_room" else "switch"
        mode = name.endswith("mode")
        registry.async_get_or_create(
            domain,
            "demo",
            name,
            suggested_object_id=name,
            device_id=device.id,
            translation_key="quiet_mode" if mode and hint == "translation" else None,
        )
        hass.states.async_set(
            domain + "." + name,
            "off",
            {"friendly_name": "Quiet mode" if mode and hint == "friendly" else "Quiet"},
        )
    found = suggest(hass, "climate.ac_room")
    if hint is None:
        hass.states.async_set("switch.ac_room_quiet_mode", "off", {})
        assert not suggest(hass, "climate.ac_room")
    assert found == (
        {"kind": "switch", "entity": "switch.ac_room_quiet_mode"} if hint else {}
    )


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    "control",
    [
        {"kind": "preset", "label": "sleep"},
        {"kind": "switch", "entity": "switch.one_quiet"},
    ],
)
async def test_review_quiet_offline(
    hass, enable_custom_integrations, aioclient_mock, native, control
):
    native_states(hass)
    saved = unit("climate.one", temperature="sensor.room", quiet_control=control)
    entry, result = await plant(hass, aioclient_mock, [saved], native_control=native)
    hass.states.async_set("climate.one", "unavailable")
    flow = result["flow_id"]
    configure = hass.config_entries.flow.async_configure
    form = await configure(
        flow, {"url": URL, "name": "Original", "native_control": native}
    )
    assert form["description_placeholders"]["quiet_warning"]
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await configure(flow, {**LIMITS, "temperature": "sensor.room"})
        if native:
            assert result["step_id"] == "native_confirm"
            result = await configure(flow, {"confirm_other_controllers_disabled": True})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["units"][0]["quiet_control"] == control
    native_states(hass, preset_modes=["none", "eco"])
    result = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    flow = result["flow_id"]
    await configure(flow, {"url": URL, "name": "Original", "native_control": native})
    result = await configure(flow, {**LIMITS, "temperature": "sensor.room"})
    field = "quiet_entity" if control["kind"] == "switch" else "quiet_label"
    assert result["errors"][field] == "invalid_quiet"


async def test_review_quiet_no_return_preset(
    hass, enable_custom_integrations, aioclient_mock
):
    native_states(hass, preset_modes=["eco", "sleep"], preset_mode="eco")
    _, result = await plant(hass, aioclient_mock, [unit("climate.one")])
    configure = hass.config_entries.flow.async_configure
    flow = result["flow_id"]
    form = await configure(flow, {"url": URL, "name": "Original"})
    assert suggested(form)["quiet_kind"] == "none"
    result = await configure(
        flow, {**LIMITS, "quiet_kind": "preset", "quiet_label": "sleep"}
    )
    assert result["errors"]["quiet_label"] == "invalid_quiet"


async def test_full_range_reconfigure(hass, enable_custom_integrations, aioclient_mock):
    saved = dict(setpoint_margin_c=1.5, setpoint_reduction_c=0.5)
    entry, flow, result = await margin_room(hass, aioclient_mock, True, **saved)
    assert not set(saved).intersection(result["data_schema"].schema)
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow, {"temperature": "sensor.room"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert saved.items() <= entry.data["units"][0].items()
