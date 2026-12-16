"""HA lifecycle, single-writer arbitration and hardware echoes for live MPC."""

from unittest.mock import patch

import pytest

from integration_tests.test_fan_native import (
    CLIMATE,
    DOWN,
    GATE,
    ROOM,
    ROOM_ATTRS,
    echo,
    fan_plant as fan_plant,
    observe,
    refresh,
)
from integration_tests.test_learning_options import (
    learning_plant as learning_plant,
    open_learning,
    reopen,
    save,
)

CONFIG = {
    "mpc_control": True,
    "outdoor_temperature": "sensor.mpc_outdoor",
    "power_sensor": "sensor.mpc_meter",
}
PLANT = {"config": CONFIG, "attrs": {"fan_mode": "40%"}}


async def test_mpc_opt_in(hass, learning_plant):
    entry, result, writes = learning_plant
    form = await open_learning(hass, result)
    assert (
        next(k for k in form["data_schema"].schema if k == "mpc_control").default()
        is False
    )
    await save(hass, form, {"mpc_control": True})
    assert entry.data["mpc_control"] is True
    await save(
        hass,
        await open_learning(hass, await reopen(hass, entry)),
        {"mpc_control": False},
    )
    assert "mpc_control" not in entry.data
    assert not writes


def meters(hass):
    hass.states.async_set("sensor.mpc_outdoor", "10", ROOM_ATTRS)
    hass.states.async_set(
        "sensor.mpc_meter", "370", {"device_class": "power", "unit_of_measurement": "W"}
    )


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_mpc_down_readback_and_handback(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
    await refresh(hass, entry)
    await observe(hass, entry, freezer, 240, "22.22")
    assert writes == [DOWN]
    await echo(hass, entry, "20%")
    native = entry.runtime_data.native
    assert native.data["fan_readback"][CLIMATE]["result"] == "confirmed"
    assert not native.data.get("fan_owned")
    assert not native._paused(CLIMATE)
    await echo(hass, entry, "40%")
    assert native._paused(CLIMATE)
    await observe(hass, entry, freezer, 240, "22.30")
    assert writes == [DOWN]


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_mpc_never_bypasses_gate_or_profile(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.2", ROOM_ATTRS)
    hass.states.async_set(GATE, "off")
    await refresh(hass, entry)
    assert not writes
    hass.states.async_set(GATE, "on")
    with patch(
        "custom_components.climatiq.mpc_policy.plan",
        return_value={
            "index": 0,
            "change": {"setpoint_c": 30},
            "power_w": [500] * 8,
            "reason": "invalid",
            "confidence": 1,
        },
    ):
        await observe(hass, entry, freezer, 200, "22.25")
        assert not writes
        assert entry.runtime_data.data[0]["mpc_decision"]["status"] == "fallback"
