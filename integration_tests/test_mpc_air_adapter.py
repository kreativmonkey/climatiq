"""Fresh air measurements reach each controller without changing its permissions."""

from unittest.mock import patch

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.climatiq.core import mpc_learning as model
from custom_components.climatiq.core.controller import evaluate
from integration_tests.test_mpc_habitat import PROFILE, ROOM, example
from integration_tests.test_fan_native import fan_plant as fan_plant
from integration_tests.test_mpc_learning import frame
from integration_tests.test_integration import start, SETUP, URL, LIMITS, native_states


async def test_area_setting_without_restart(hass, fan_plant):
    entry, writes, *_ = fan_plant
    before = entry.runtime_data
    number = er.async_get(hass).async_get_entity_id(
        "number", "climatiq", entry.entry_id + "_heated_area_m2"
    )
    assert hass.states.get(number).state == "unknown"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": number, "value": 140.5}, blocking=True
    )
    assert entry.runtime_data is before and entry.data["heated_area_m2"] == 140.5
    await hass.config_entries.async_reload(entry.entry_id)
    assert float(hass.states.get(number).state) == 140.5
    assert not writes


def air_inputs(hass):
    for name, value, kind, unit in [
        ("airflow", 40, "volume_flow_rate", "m³/h"),
        ("supply", 18, "temperature", "°C"),
        ("outdoor", 5, "temperature", "°C"),
        ("extract", 21, "temperature", "°C"),
    ]:
        hass.states.async_set(
            "sensor." + name,
            str(value),
            {"device_class": kind, "unit_of_measurement": unit},
        )


async def test_local_air_config(hass, enable_custom_integrations, aioclient_mock):
    native_states(hass)
    air_inputs(hass)
    hass.states.async_set(
        "sensor.probe",
        "22",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    aioclient_mock.get(URL + "/v1/health", json={"service": "climatiq", "api": 1})
    aioclient_mock.post(
        URL + "/v1/assess", json={"comfort": ["within"], "defrost_per_hour": None}
    )
    key = await start(hass)
    flow = hass.config_entries.flow.async_configure
    assert (
        await flow(key, {**SETUP, "heated_area_m2": 82, "climate": ["climate.one"]})
    )["step_id"] == "room"
    data = {
        **LIMITS,
        "temperature": "sensor.probe",
        "local_supply_temperature": "sensor.supply",
        "local_ventilation_flow": "sensor.airflow",
    }
    bad = await flow(key, {**data, "local_extract_temperature": "sensor.supply"})
    assert bad["errors"] == {"local_extract_temperature": "duplicate_observation"}
    result = await flow(key, data)
    await hass.async_block_till_done()
    assert result["result"].data["heated_area_m2"] == 82
    assert (
        result["result"].data["units"][0]["local_supply_temperature"] == "sensor.supply"
    )


@pytest.mark.parametrize(
    "fan_plant",
    [
        {
            "config": {
                "outdoor_temperature": "sensor.outdoor",
                "ventilation_flow": "sensor.airflow",
                "extract_temperature": "sensor.extract",
                "supply_temperature": "sensor.supply",
            }
        }
    ],
    indirect=True,
)
async def test_central_readings_and_fallback(hass, fan_plant):
    entry, writes, *_ = fan_plant
    air_inputs(hass)

    async def current():
        await entry.runtime_data.async_refresh()
        state = next(
            s
            for s in hass.states.async_all("sensor")
            if s.attributes.get("climatiq_system") == entry.entry_id
        )
        return state.attributes["building_model"]["ventilation"]

    air = await current()
    assert air["mode"] == "central" and air["status"] == "learning"
    assert air["system_sensible_w"] == pytest.approx(-40.2)
    hass.states.async_set("sensor.supply", "unavailable")
    stale = await current()
    assert (
        stale["status"] == "partial"
        and stale["adjustment_k_h"] == 0
        and stale["system_sensible_w"] is None
    )
    assert not writes


def test_air_is_validated_again_on_mpc_residuals():
    state = {}
    for ts in range(0, 901, 30):
        model.observe(state, frame(ts, air_k_h=-0.4, air_source="a"))
    errors = state["air_trials"]["climate.a"]["errors"]
    assert len(errors) == 1
    current = frame(930, air_k_h=-0.4, air_source="a")
    units = current["units"]
    baseline = model.predict(state, current, units)
    errors[:] = [[0.2, 0.1]] * 24
    corrected = model.predict(state, current, units)
    assert corrected["rooms_c"][0] == pytest.approx(baseline["rooms_c"][0] - 0.1)
    assert corrected["rooms_c"][1] == baseline["rooms_c"][1]
    units[0]["air_source"] = "new"
    assert model.predict(state, current, units) == baseline
    errors[:] = [[0.1, 0.2]] * 24
    units[0]["air_source"] = "a"
    assert model.predict(state, current, units) == baseline


def test_ventilation_limits_recovery_only_with_evidence():
    profile = dict(
        PROFILE, heat_k_h=1.3, ventilation=dict(adjustment_k_h=-0.7, status="learning")
    )
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: profile},
    ):

        def run():
            return evaluate({}, example(), {"mode": "away"})[0]["occupancy_plan"][
                "reason"
            ]

        assert run() != "insufficient_heat"
        profile["ventilation"]["status"] = "validated"
        assert run() == "insufficient_heat"


@pytest.mark.parametrize(
    "bad", [dict(air_k_h=None), dict(air_source="b"), dict(air_k_h=0.4)]
)
def test_interrupted_ventilation_is_not_evidence_for_mpc(bad):
    state = {}
    for ts in range(0, 901, 30):
        air = {"air_k_h": -0.4, "air_source": "a"}
        if ts == 30:
            air.update(bad)
        model.observe(state, frame(ts, **air))
    assert state["samples"] == 1
    assert not state.get("air_trials")
