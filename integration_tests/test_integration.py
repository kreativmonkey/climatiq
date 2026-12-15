from unittest.mock import patch

import pytest

from homeassistant import config_entries
from homeassistant.helpers import area_registry, entity_registry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.data_entry_flow import FlowResultType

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
    assert entry.data["controller_status"] is None
    assert entry.data["enable_preview"] is False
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
    assert entry.data["controller_status"] is None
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
    assert suggested(result)["controller_status"] == "sensor.controller"
    assert suggested(result)["enable_preview"] is True
    result = await hass.config_entries.flow.async_configure(
        flow, {"url": URL, "name": "Changed", "enable_preview": False}
    )
    result = await hass.config_entries.flow.async_configure(flow, {})
    assert suggested(result)["min_c"] == 20
    with patch("custom_components.climatiq.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(flow, {})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert [item["slot"] for item in entry.data["units"]] == [1, 0]
    assert [item["min_c"] for item in entry.data["units"]] == [18, 20]
    assert entry.data["controller_status"] is None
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
        flow, {"url": URL, "name": "Changed", "controller_status": "sensor.missing"}
    )
    assert result["errors"] == {"controller_status": "invalid_controller_status"}
    result = await hass.config_entries.flow.async_configure(
        flow,
        {
            "url": URL,
            "name": "Changed",
            "controller_status": "sensor.controller",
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
    assert entry.data["controller_status"] == "sensor.controller"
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
