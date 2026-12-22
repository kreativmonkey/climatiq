"""Optional learning settings through the real HA reconfiguration lifecycle."""

from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import InvalidData
from homeassistant.helpers import entity_registry as er

from app import server
from custom_components.climatiq import api
from integration_tests.test_integration import native_states, plant, suggested, unit

INPUTS = {
    "weather_entity": "weather.context",
    "price_entity": "sensor.price",
    "pv_entity": "sensor.pv",
    "pv_tomorrow_entity": "sensor.pv_tomorrow",
    "surplus_entity": "sensor.surplus",
}
OPTIONS = {**INPUTS, "optional_max_age_s": 900, "adaptive_range": True}
ECONOMIC_OPTIONS = {
    "economic_control": True,
    "base_load_kw": 4.5,
    "export_eur_kwh": 0.08,
}
FAN_OPTIONS = {
    "fan_control": True,
    "fan_exploration": True,
    "fan_min_percent": 15,
    "fan_max_percent": 55,
    "fan_start_hour": 7,
    "fan_end_hour": 22,
}


@pytest.fixture
async def learning_plant(hass, enable_custom_integrations, aioclient_mock, request):
    mode = getattr(request, "param", "native")
    native_states(hass, hvac_modes=["heat", "off"])
    hass.states.async_set("input_boolean.enable", "on")
    for entity in INPUTS.values():
        hass.states.async_set(entity, "sunny" if entity.startswith("weather.") else "1")
    entry, result = await plant(
        hass,
        aioclient_mock,
        [unit("climate.one", temperature="sensor.room", slot=7, setpoint_margin_c=0.5)],
        native_control=mode == "native",
        shadow_control=mode == "shadow",
        automatic_heat=["climate.one"],
        automatic_selection=["climate.one"],
        control_enable="input_boolean.enable",
        retained_setting={"preserve": True},
        **({"controller_status": "sensor.retired"} if mode == "legacy" else {}),
    )
    writes = []

    async def record(call):
        writes.append((call.service, dict(call.data)))

    for service in ("set_temperature", "set_hvac_mode", "turn_on", "turn_off"):
        hass.services.async_register("climate", service, record)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {
                "service": "climatiq",
                "api": 1,
                "setpoint_margin": True,
                "heat_start": True,
            }
        return {
            "assess": server.assess,
            "control": server.control,
            "preview": server.preview,
        }[path](payload)

    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, result, writes


async def open_learning(hass, result):
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"url": "http://ignored", "name": "Ignored", "learning_only": True},
    )
    assert result["step_id"] == "learning_options"
    return result


async def reopen(hass, entry):
    return await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )


async def save(hass, result, values):
    result = await hass.config_entries.flow.async_configure(result["flow_id"], values)
    assert result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()
    return result


async def test_defaults_selectors_and_no_implicit_opt_in(hass, learning_plant):
    entry, result, writes = learning_plant
    before = deepcopy(dict(entry.data))
    assert "learning_only" in result["data_schema"].schema
    result = await open_learning(hass, result)
    schema = result["data_schema"].schema
    for field in INPUTS:
        assert schema[field].config["domain"] == [
            "weather" if field == "weather_entity" else "sensor"
        ]
    assert schema["pv_entity"].config == schema["pv_tomorrow_entity"].config
    age = next(key for key in schema if key == "optional_max_age_s")
    adaptive = next(key for key in schema if key == "adaptive_range")
    assert age.default() == 600
    assert adaptive.default() is False
    economic_control = next(key for key in schema if key == "economic_control")
    assert economic_control.default() is False
    assert schema["base_load_kw"].config["min"] == 0
    assert schema["base_load_kw"].config["max"] == 100
    assert schema["export_eur_kwh"].config["max"] == 5
    assert schema["fixed_eur_kwh"].config["max"] == 5
    assert next(key for key in schema if key == "fan_control").default() is False
    assert next(key for key in schema if key == "fan_exploration").default() is False
    assert schema["fan_max_percent"].config["min"] == 20
    assert schema["fan_max_percent"].config["max"] == 100
    assert schema["fan_min_percent"].config["min"] == 1
    assert schema["fan_min_percent"].config["max"] == 99
    assert next(key for key in schema if key == "fan_max_percent").default() == 40
    assert next(key for key in schema if key == "fan_start_hour").default() == 8
    assert next(key for key in schema if key == "fan_end_hour").default() == 20
    assert entry.data == before
    await save(hass, result, {})
    assert dict(entry.data) == {
        **before,
        "optional_max_age_s": 600,
        "adaptive_range": False,
    }
    assert writes == []


async def test_fan_options_are_independent_and_preserve_normal_configuration(
    hass, learning_plant
):
    entry, result, writes = learning_plant
    before = deepcopy(dict(entry.data))
    await save(hass, await open_learning(hass, result), FAN_OPTIONS)
    assert dict(entry.data) == {
        **before,
        "optional_max_age_s": 600,
        "adaptive_range": False,
        **FAN_OPTIONS,
    }
    assert entry.data["native_control"] is True
    result = await open_learning(hass, await reopen(hass, entry))
    await save(
        hass,
        result,
        {
            "fan_control": False,
            "fan_exploration": False,
            "fan_max_percent": None,
            "fan_min_percent": None,
            "fan_start_hour": None,
            "fan_end_hour": None,
        },
    )
    assert not set(FAN_OPTIONS).intersection(entry.data)
    assert entry.data["native_control"] is True
    assert writes == []


@pytest.mark.parametrize(
    "values",
    [
        {"fan_exploration": True},
        {"fan_max_percent": 19},
        {"fan_max_percent": 101},
        {"fan_min_percent": 0},
        {"fan_min_percent": 100},
        {"fan_max_percent": 40.0},
        {"fan_start_hour": -1},
        {"fan_start_hour": 24},
        {"fan_end_hour": 0},
        {"fan_end_hour": 25},
        {"fan_start_hour": 20, "fan_end_hour": 20},
        {"fan_start_hour": 21, "fan_end_hour": 20},
        {"fan_min_percent": 40, "fan_max_percent": 40},
        {"fan_control": 1},
        {"fan_exploration": 1},
    ],
)
async def test_bad_fan_options_never_change_entry(hass, learning_plant, values):
    entry, result, _ = learning_plant
    before = deepcopy(dict(entry.data))
    result = await open_learning(hass, result)
    try:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], values
        )
    except InvalidData:
        pass
    else:
        assert result["errors"]
    assert entry.data == before


async def test_economic_options_save_and_clear_without_changing_permissions(
    hass, learning_plant
):
    entry, result, writes = learning_plant
    before = deepcopy(dict(entry.data))
    await save(hass, await open_learning(hass, result), ECONOMIC_OPTIONS)
    assert dict(entry.data) == {
        **before,
        "optional_max_age_s": 600,
        "adaptive_range": False,
        **ECONOMIC_OPTIONS,
    }
    assert entry.data["native_control"] is True
    result = await open_learning(hass, await reopen(hass, entry))
    assert {
        key: suggested(result)[key]
        for key in ("economic_control", "base_load_kw", "export_eur_kwh")
    } == {"economic_control": True, "base_load_kw": 4.5, "export_eur_kwh": 0.08}
    await save(hass, result, {})
    assert not set(ECONOMIC_OPTIONS).intersection(entry.data)
    assert entry.data["native_control"] is True
    assert writes == []


async def test_fixed_tariff_requires_no_dynamic_price(hass, learning_plant):
    entry, result, _ = learning_plant
    result = await open_learning(hass, result)
    await save(hass, result, {"fixed_eur_kwh": 0.3})
    assert entry.data["fixed_eur_kwh"] == 0.3
    result = await open_learning(hass, await reopen(hass, entry))
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"price_entity": INPUTS["price_entity"], "fixed_eur_kwh": 0.3},
    )
    assert result["errors"] == {"fixed_eur_kwh": "fixed_tariff_conflict"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("economic_control", 1),
        ("base_load_kw", -0.1),
        ("base_load_kw", 100.1),
        ("base_load_kw", True),
        ("export_eur_kwh", 5.1),
        ("export_eur_kwh", float("nan")),
        ("fixed_eur_kwh", -0.1),
    ],
)
async def test_bad_economic_options_never_change_entry(
    hass, learning_plant, field, value
):
    entry, result, _ = learning_plant
    before = deepcopy(dict(entry.data))
    result = await open_learning(hass, result)
    try:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {field: value}
        )
    except InvalidData:
        pass
    else:
        assert result["errors"] == {
            field: "invalid_economic_control"
            if field == "economic_control"
            else "invalid_economic_value"
        }
    assert entry.data == before


@pytest.mark.parametrize(
    "learning_plant", ["native", "shadow", "monitor", "legacy"], indirect=True
)
async def test_save_preserves_permissions_units_and_existing_veto(hass, learning_plant):
    entry, result, writes = learning_plant
    before = deepcopy(dict(entry.data))
    result = await open_learning(hass, result)
    await save(hass, result, OPTIONS)
    if not before.get("native_control"):
        before["automatic_heat"] = []
    assert dict(entry.data) == {**before, **OPTIONS}
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert writes == []
    result = await open_learning(hass, await reopen(hass, entry))
    assert suggested(result) == OPTIONS
    hass.config_entries.flow.async_abort(result["flow_id"])


@pytest.mark.parametrize("manual_off", [False, True])
async def test_learning_changes_do_not_rearm_manual_pause(
    hass, learning_plant, manual_off
):
    entry, result, writes = learning_plant
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get("climate.one")
    hass.states.async_set(
        "climate.one",
        "off" if manual_off else "heat",
        {**state.attributes, "temperature": 22.5},
    )
    await hass.async_block_till_done()
    controller = entry.runtime_data.native
    before = deepcopy(await controller.store.async_load())
    until = before["paused"]["climate.one"]
    result = await open_learning(hass, result)
    await save(hass, result, OPTIONS)
    assert await entry.runtime_data.native.store.async_load() == before
    assert entry.runtime_data.native.data["paused"]["climate.one"] == until
    if manual_off:
        assert entry.runtime_data.native.data["held"]["climate.one"] is True
    assert writes == []


async def test_clear_sources_and_restore_age_and_adaptive_defaults(
    hass, learning_plant
):
    entry, result, _ = learning_plant
    before = deepcopy(dict(entry.data))
    await save(hass, await open_learning(hass, result), OPTIONS)
    result = await open_learning(hass, await reopen(hass, entry))
    await save(hass, result, {})
    assert dict(entry.data) == {
        **before,
        "optional_max_age_s": 600,
        "adaptive_range": False,
    }
    assert not set(INPUTS).intersection(entry.data)


@pytest.mark.parametrize("age", [60, 3600])
async def test_age_bounds_are_accepted(hass, learning_plant, age):
    entry, result, _ = learning_plant
    await save(hass, await open_learning(hass, result), {"optional_max_age_s": age})
    assert entry.data["optional_max_age_s"] == age
    assert type(entry.data["optional_max_age_s"]) is int


@pytest.mark.parametrize("age", [59, 3601, 600.5, True, float("inf"), float("nan")])
async def test_bad_age_never_changes_existing_entry(hass, learning_plant, age):
    entry, result, _ = learning_plant
    before = deepcopy(dict(entry.data))
    result = await open_learning(hass, result)
    try:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"optional_max_age_s": age}
        )
    except InvalidData:
        pass
    else:
        assert result["errors"] == {"optional_max_age_s": "invalid_optional_max_age"}
    assert entry.data == before


@pytest.mark.parametrize("field", list(INPUTS))
async def test_missing_new_entity_is_rejected(hass, learning_plant, field):
    entry, result, _ = learning_plant
    before = deepcopy(dict(entry.data))
    result = await open_learning(hass, result)
    domain = "weather" if field == "weather_entity" else "sensor"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {field: f"{domain}.missing"}
    )
    assert result["errors"] == {field: "invalid_learning_entity"}
    assert entry.data == before


async def test_unavailable_registry_and_missing_saved_sources_can_be_kept_or_cleared(
    hass, learning_plant
):
    entry, result, _ = learning_plant
    registry = er.async_get(hass)
    item = registry.async_get_or_create("sensor", "test", "registered_price")
    hass.states.async_set(INPUTS["weather_entity"], "unavailable")
    await save(
        hass,
        await open_learning(hass, result),
        {"price_entity": item.entity_id, "weather_entity": INPUTS["weather_entity"]},
    )
    registry.async_remove(item.entity_id)
    result = await open_learning(hass, await reopen(hass, entry))
    assert suggested(result)["price_entity"] == item.entity_id
    await save(hass, result, {"price_entity": item.entity_id})
    assert entry.data["price_entity"] == item.entity_id
    await save(hass, await open_learning(hass, await reopen(hass, entry)), {})
    assert "price_entity" not in entry.data


async def test_derived_inputs_are_rejected(hass, learning_plant):
    entry, result, _ = learning_plant
    sensor = next(
        item for item in hass.data["climatiq"] if item.coordinator.config_entry is entry
    )
    result = await open_learning(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"pv_entity": sensor.entity_id}
    )
    assert result["errors"] == {"pv_entity": "derived_metric_input"}


async def test_mode_only_switch_retains_learning_values(hass, learning_plant):
    entry, result, writes = learning_plant
    await save(hass, await open_learning(hass, result), OPTIONS)
    result = await hass.config_entries.flow.async_configure(
        (await reopen(hass, entry))["flow_id"],
        {"url": "http://ignored", "name": "Ignored", "control_only": True},
    )
    assert result["step_id"] == "control_mode"
    await save(hass, result, {"mode": "shadow", "confirm_mode_change": True})
    assert {key: entry.data[key] for key in OPTIONS} == OPTIONS
    result = await hass.config_entries.flow.async_configure(
        (await reopen(hass, entry))["flow_id"],
        {"url": "http://ignored", "name": "Ignored", "control_only": True},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mode": "native", "confirm_mode_change": True}
    )
    assert result["step_id"] == "native_start"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "native_confirm"
    await save(hass, result, {"confirm_other_controllers_disabled": True})
    assert {key: entry.data[key] for key in OPTIONS} == OPTIONS
    assert writes == []


async def test_initial_setup_does_not_offer_learning_reconfiguration(
    hass, enable_custom_integrations
):
    result = await hass.config_entries.flow.async_init(
        "climatiq", context={"source": config_entries.SOURCE_USER}
    )
    assert "learning_only" not in result["data_schema"].schema
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_replace_price_entity_with_fixed_tariff(hass, learning_plant):
    entry, result, _ = learning_plant
    await save(
        hass,
        await open_learning(hass, result),
        {"price_entity": INPUTS["price_entity"]},
    )
    result = await open_learning(hass, await reopen(hass, entry))
    assert suggested(result)["price_entity"] == INPUTS["price_entity"]
    await save(hass, result, {"fixed_eur_kwh": 0.284})
    assert "price_entity" not in entry.data
    assert entry.data["fixed_eur_kwh"] == 0.284


@pytest.mark.parametrize("learning_plant", ["monitor", "shadow"], indirect=True)
async def test_non_native_sensor_hides_stale_start(hass, learning_plant):
    entry, _, _ = learning_plant
    sensor = next(
        item for item in hass.data["climatiq"] if item.coordinator.config_entry is entry
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": ["climate.one"]}
    )
    sensor.async_write_ha_state()
    assert "automatic_heat" not in hass.states.get(sensor.entity_id).attributes


@pytest.mark.parametrize(
    "learning_plant", ["monitor", "shadow", "native"], indirect=True
)
async def test_setup_start_permissions_are_idempotent(hass, learning_plant):
    entry, _, writes = learning_plant
    expected = ["climate.one"] if entry.data["native_control"] else []
    assert entry.data["automatic_heat"] == entry.data["automatic_selection"] == expected
    assert entry.data["control_enable"] == "input_boolean.enable"
    with patch.object(
        hass.config_entries,
        "async_update_entry",
        wraps=hass.config_entries.async_update_entry,
    ) as update:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert not any(call.args[0] is entry for call in update.call_args_list)
    assert writes == []
