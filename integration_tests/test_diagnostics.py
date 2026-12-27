"""The export must help with foreign installations without describing the home."""

from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq.api import BackendError
from custom_components.climatiq.diagnostics import (
    REDACTED,
    _mpc,
    _Redactor,
    async_get_config_entry_diagnostics,
)
from integration_tests.test_fan_native import (
    CLIMATE,
    GATE,
    ROOM,
    fan_plant as fan_plant,
    observe,
)
from integration_tests.test_shadow import shadow_plant as shadow_plant

MPC = {
    "config": {
        "name": "Familie Beispiel",
        "mpc_control": True,
        "outdoor_temperature": "sensor.garten_beispiel",
        "power_sensor": "sensor.zaehler_beispiel",
    },
    "attrs": {"fan_modes": ["Auto", "20%", "40%"], "friendly_name": "Beispielzimmer"},
}


@pytest.mark.parametrize("fan_plant", [MPC], indirect=True)
async def test_export_is_useful_and_anonymous(hass, fan_plant, freezer):
    entry, writes, *_ = fan_plant
    await observe(hass, entry, freezer)
    before = len(writes)
    coordinator = entry.runtime_data
    coordinator.data[0]["occupancy_plan"] = {"mode": "vacation", "return_ts": 1}
    coordinator.native.data["note"] = "Beispiel ist im Urlaub"
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert len(writes) == before

    text = json.dumps(result, allow_nan=False, ensure_ascii=False)
    for private in (
        CLIMATE,
        ROOM,
        GATE,
        "synthetic",
        "eispiel",
        "fan-backend",
        entry.entry_id,
        "vacation",
    ):
        assert private not in text

    assert not any(
        isinstance(section, dict) and "unavailable" in section
        for section in result.values()
    )
    assert result["config"]["url"] == REDACTED
    unit = result["config"]["units"][0]
    assert (unit["climate"], unit["temperature"]) == ("climate_1", "sensor_2")
    device = result["sources"]["climate_1"]
    assert device["state"] == "heat"
    assert device["attributes"]["fan_modes"] == ["Auto", "20%", "40%"]
    # Labels with capitals must survive outside the capability lists, too.
    assert result["native"]["state"]["observed"]["climate_1"] == ["heat", 24, "20%"]
    assert result["rooms"][0]["room_c"] == 21
    assert result["rooms"][0]["automation_state"] == "active"
    assert result["update"] == {"success": True, "error": None}
    assert result["mpc"]["decision"]["status"]
    assert result["history_48h"]["climate_1"][-1][1] == 21


async def test_registry_details_and_broken_section(hass, fan_plant):
    entry, *_ = fan_plant
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("demo", "serial-123")},
        manufacturer="Panasonic",
        model="CS-Z25",
        name="Beispielzimmer",
    )
    item = er.async_get(hass).async_get_or_create(
        "climate", "demo", "serial-123", suggested_object_id="synthetic_fan"
    )
    er.async_get(hass).async_update_entity(item.entity_id, device_id=device.id)
    entry_entity = item.entity_id
    data = {
        **entry.data,
        "units": [{**entry.data["units"][0], "climate": entry_entity}],
    }
    hass.config_entries.async_update_entry(entry, data=data)
    with patch(
        "custom_components.climatiq.diagnostics._native", side_effect=ValueError("Haus")
    ):
        result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["native"] == {"unavailable": "ValueError"}
    source = result["sources"][result["config"]["units"][0]["climate"]]
    assert (source["platform"], source["manufacturer"], source["model"]) == (
        "demo",
        "Panasonic",
        "CS-Z25",
    )
    assert "serial-123" not in json.dumps(result)


async def test_export_without_running_integration(hass):
    entry = MockConfigEntry(
        domain="climatiq",
        data={"url": "http://home.invalid", "units": [{"climate": "climate.bad"}]},
    )
    entry.add_to_hass(hass)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert set(result) == {"config", "sources"}
    assert result["sources"]["climate_1"]["state"] is None


@pytest.mark.parametrize(
    "secret",
    [
        "anna",
        "anna.beispiel",
        "192.168.1.20",
        "192.168.1.20:8099",
        "00:11:22:aa:bb:cc",
        "a2748b7a4c18e7b465ebd907d6a33fe16c694223",
        "http://home.invalid",
        "anna@home.invalid",
        "climate.a:anna>20%",
    ],
)
def test_unknown_text_is_redacted(secret):
    redactor = _Redactor(["Auto"])
    result = json.dumps(redactor.copy({"later_field": secret, "list": [[secret]]}))
    for part in ("anna", "beispiel", "192", "00:11", "a2748", "home"):
        assert part not in result
    if secret != "anna":  # Lowercase words are field names when used as a key.
        assert secret not in json.dumps(redactor.copy({secret: 1}))


@pytest.mark.parametrize("field", ["reason", "model", "fan_mode"])
@pytest.mark.parametrize(
    "secret", ["192.168.1.20", "00:11:22:aa:bb:cc", "a2748b7a4c18", "x@home.invalid"]
)
def test_identifiers_are_redacted_in_readable_fields(field, secret):
    assert _Redactor().copy({field: secret}) == {field: REDACTED}


def test_useful_text_survives():
    data = {
        "reason": "insufficient_history",
        "status": {"climate.a": "active"},
        "observed": {"climate.a": ["heat", 21.5, "Auto"]},
        "evidence": {"climate.a:Auto>20%:1:24": {"result": "negative"}},
        "sources": ["mpc+profile"],
        "model": "CS-Z25 (indoor)",
        "at": "2026-01-02T03:04:05+00:00",
    }
    assert _Redactor(["Auto"]).copy(data) == {
        **data,
        "status": {"climate_1": "active"},
        "observed": {"climate_1": ["heat", 21.5, "Auto"]},
        "evidence": {"climate_1:Auto>20%:1:24": {"result": "negative"}},
    }
    hidden = _Redactor().copy({"a" * 64: 1, "b" * 64: 2})
    assert hidden == {"key_1": 1, "key_2": 2}


async def test_text_of_a_sensor_is_redacted(hass):
    entry = MockConfigEntry(
        domain="climatiq", data={"units": [{"fan_feedback": "sensor.fan"}]}
    )
    entry.add_to_hass(hass)
    for state, expected in (("anna", REDACTED), ("21.5", "21.5"), ("off", "off")):
        hass.states.async_set("sensor.fan", state)
        result = await async_get_config_entry_diagnostics(hass, entry)
        assert result["sources"]["sensor_1"]["state"] == expected


@pytest.mark.parametrize("fan_plant", [MPC], indirect=True)
async def test_absence_does_not_change_the_export(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    await observe(hass, entry, freezer)
    coordinator = entry.runtime_data
    native, room = coordinator.native, coordinator.data[0]

    def state(mode, low, reason, start):
        room.update(
            min_c=low,
            max_c=low + 2,
            comfort="within" if mode == "away" else "below",
            occupancy_plan={"mode": mode, "reason": reason, "return_ts": start},
            mpc_plan={"setpoint_c": [low] * 30},
        )
        native.data["fan_owned"] = {"mpc_target_c": low}
        native.mpc.forecast = {"start": None, "power_w": [low] * 192}
        pending = {"start_ts": start, "target_c": low} if start else None
        coordinator.habitat.recovery_metrics = {
            "samples": 0,
            "pending": int(bool(start)),
            "zones": {ROOM: {"samples": 0, "pending": pending}},
        }

    state("home", 21.5, "home", None)
    home = await async_get_config_entry_diagnostics(hass, entry)
    state("away", 18, "scheduled_setback", 1_900_000_000)
    assert await async_get_config_entry_diagnostics(hass, entry) == home
    assert home["rooms"][0]["min_c"] == REDACTED
    assert home["config"]["units"][0]["min_c"] == 21.5


def runtime(coordinator):
    native = coordinator.native
    mpc = native and native.mpc
    return deepcopy(
        (
            dict(coordinator.config_entry.data),
            coordinator.data,
            coordinator.input_quality,
            coordinator.planning.summary,
            coordinator.learning.rows,
            native
            and (native.data, native.online, native.persistence_ok, native.revision),
            mpc and (mpc.model, mpc.diagnostics, mpc.forecast, mpc.fan_feedback),
        )
    )


async def export_without_side_effects(hass, entry):
    calls = []
    hass.bus.async_listen(EVENT_CALL_SERVICE, calls.append)
    before = runtime(entry.runtime_data)
    states = hass.states.async_all()
    with patch("homeassistant.helpers.storage.Store.async_save") as save:
        result = await async_get_config_entry_diagnostics(hass, entry)
        await hass.async_block_till_done()
    assert runtime(entry.runtime_data) == before
    assert hass.states.async_all() == states
    assert not calls and not save.called
    assert not [k for k, v in result.items() if "unavailable" in (v or ())]
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize("fan_plant", [MPC], indirect=True)
async def test_native_export_has_no_side_effects(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    await observe(hass, entry, freezer)
    result = await export_without_side_effects(hass, entry)
    assert {"native", "mpc", "recovery"} <= result.keys()
    # A damaged pause locks native control when its status is read.
    entry.runtime_data.native.data["paused"][CLIMATE] = "broken"
    await export_without_side_effects(hass, entry)


async def test_shadow_export(hass, shadow_plant):
    entry, *_ = shadow_plant
    result = await export_without_side_effects(hass, entry)
    assert "native" not in result
    assert result["config"]["shadow_control"] is True
    assert result["rooms"][0]["shadow_state"]


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {"native_control": False, "fan_control": False}}],
    indirect=True,
)
async def test_monitoring_export(hass, fan_plant):
    entry, *_ = fan_plant
    result = await export_without_side_effects(hass, entry)
    assert "native" not in result
    assert result["rooms"][0]["room_c"] == 21


async def test_download(hass, fan_plant, hass_client):
    entry, *_ = fan_plant
    assert await async_setup_component(hass, "diagnostics", {})
    client = await hass_client()
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 200
    data = (await response.json())["data"]
    assert data["sources"]["climate_1"]["state"] == "heat"


async def test_export_after_failed_setup(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain="climatiq",
        data={
            "url": "http://home.invalid",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "units": [
                {
                    "climate": "climate.bad",
                    "temperature": None,
                    "min_c": 20,
                    "max_c": 22,
                }
            ],
        },
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.climatiq.coordinator.assess", side_effect=BackendError
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert set(result) == {"config", "sources"}
    await hass.config_entries.async_remove(entry.entry_id)


def test_current_preset_and_planned_consumption_are_hidden():
    copy = _Redactor(["away", "eco"]).copy(
        {"preset_mode": "away", "preset_modes": ["away", "eco"]}
    )
    assert copy == {"preset_mode": REDACTED, "preset_modes": ["away", "eco"]}
    mpc = SimpleNamespace(
        diagnostics={"status": "active", "energy_kwh": 3.2, "cost_eur": 0.9},
        model={},
        imported=0,
        response_metrics={},
        device_response={},
        fan_response={},
        fan_feedback={},
        forecast={},
    )
    assert _mpc(mpc)["decision"] == {"status": "active"}
