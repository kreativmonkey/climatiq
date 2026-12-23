"""HA lifecycle for passive prediction errors under native control."""

from datetime import timedelta
from unittest.mock import patch

import pytest

from integration_tests.test_fan_native import (
    ROOM,
    ROOM_ATTRS,
    observe,
    refresh,
    fan_plant as fan_plant,
)
from integration_tests.test_mpc_live import CONFIG, meters

PLANT = {"attrs": {"temperature": 22}, "config": {**CONFIG, "fan_control": False}}


def diagnostics(hass):
    return {
        s.attributes["climatiq_metric"]: s
        for s in hass.states.async_all("sensor")
        if s.attributes.get("climatiq_metric", "").startswith("forecast_")
    }


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_live_forecast_meters_and_restore(hass, fan_plant, freezer):
    entry, writes, *_ = fan_plant
    before = diagnostics(hass)
    assert len(before) == 6
    assert all(s.state == "unknown" for s in before.values())
    freezer.tick(timedelta(seconds=30))
    meters(hass)
    hass.states.async_set(ROOM, "22", ROOM_ATTRS)
    with patch("custom_components.climatiq.core.mpc_policy.plan", return_value={}):
        await refresh(hass, entry)
        mpc = entry.runtime_data.native.mpc
        forecast = mpc.model["pending"]["prediction"]["power_w"]
        for _ in range(15):
            freezer.tick(timedelta(seconds=60))
            meters(hass)
            await observe(hass, entry, freezer, 0, "22.0")
        energy = diagnostics(hass)["forecast_energy"]
        heating = diagnostics(hass)["forecast_heating"]
        assert heating.attributes["samples"] == 1
        assert heating.attributes["energy"]["samples"] == 1
        assert energy.attributes["samples"] == 1
        assert energy.attributes["unit_of_measurement"] == "kWh"
        assert float(energy.state) == pytest.approx(abs(forecast - 370) / 4000)
        assert energy.attributes["skill_pct"] is None
        assert diagnostics(hass)["forecast_fan"].state == "unknown"
        assert not writes
        await hass.config_entries.async_reload(entry.entry_id)
        assert diagnostics(hass)["forecast_energy"].attributes["samples"] == 1
        assert not writes


@pytest.mark.parametrize("fan_plant", [{}], indirect=True)
async def test_recovery_does_not_require_mpc(hass, fan_plant):
    assert set(diagnostics(hass)) == {"forecast_recovery"}
    assert (
        diagnostics(hass)["forecast_recovery"].attributes["unit_of_measurement"]
        == "min"
    )


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {"outdoor_temperature": "sensor.external", "fan_control": False}}],
    indirect=True,
)
async def test_real_trip_scores_return_and_survives_reload(hass, fan_plant, freezer):
    from homeassistant.util import dt as dt_util
    from integration_tests.test_mpc_habitat import PROFILE
    from integration_tests.test_mpc_trip import change

    entry, writes, *_ = fan_plant
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    hass.states.async_set("sensor.external", "4", ROOM_ATTRS)
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: PROFILE},
    ):
        await change(hass, entry, "return_ts", dt_util.utcnow() + timedelta(hours=8))
        await change(hass, entry, "mode", "vacation")
        await observe(hass, entry, freezer, 60, "21.3")
        assert (
            entry.runtime_data.data[0]["occupancy_plan"]["reason"]
            == "scheduled_setback"
        )
        await change(hass, entry, "mode", "home")
        await refresh(hass, entry)
        metric = diagnostics(hass)["forecast_recovery"]
        assert metric.attributes["pending"] == 1 and metric.state == "unknown"
        await observe(hass, entry, freezer, 600, "21.5")
        metric = diagnostics(hass)["forecast_recovery"]
        assert metric.attributes["samples"] == 1
        assert metric.attributes["zones"][ROOM]["last"]["actual_minutes"] == 10
        await hass.config_entries.async_reload(entry.entry_id)
        assert diagnostics(hass)["forecast_recovery"].state == metric.state
        assert not writes


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize("flag", ["possible", "active"])
async def test_defrost_discards_interrupted_heating_quarter(
    hass, fan_plant, freezer, flag
):
    entry, *_ = fan_plant
    controller = entry.runtime_data.native.mpc
    with patch("custom_components.climatiq.core.mpc_policy.plan", return_value={}):
        for minute in range(24):
            freezer.tick(60)
            meters(hass)
            if minute == 7:
                assert controller.model.get("pending")
                with patch.object(
                    entry.runtime_data,
                    "_observe_plant",
                    return_value={"defrost_state": flag},
                ):
                    await observe(hass, entry, freezer, 0, "22.0")
                assert not controller.model.get("pending")
            else:
                await observe(hass, entry, freezer, 0, "22.0")
            for kind in ("heating", "energy"):
                assert len(controller.responses.get(kind, [])) == int(minute == 23)
