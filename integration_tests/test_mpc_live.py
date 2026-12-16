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


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_real_native_seed_reload_and_no_data_leak(
    hass, fan_plant, freezer, tmp_path
):
    import json
    from custom_components.climatiq.mpc import PredictiveControl, sources

    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.2", ROOM_ATTRS)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    assert mpc.model["pending"]["origin"]["units"][0]["temperature"] == ROOM
    for _ in range(3):
        meters(hass)
        await observe(hass, entry, freezer, 300, "22.2")
    assert mpc.model["samples"] == 1
    seed = {"model": mpc.model, "forecast": mpc.history, "sources": sources(entry.data)}
    path = tmp_path / "test.mpc.json"
    await hass.async_add_executor_job(path.write_text, json.dumps(seed))
    await mpc.store.async_remove()
    check = PredictiveControl(entry.runtime_data.native)
    from custom_components.climatiq.learning import _read_seed

    with patch(
        "custom_components.climatiq.mpc._read_seed",
        side_effect=lambda _: _read_seed(path),
    ):
        await check.load()
    assert check.loaded and check.imported == 1 and "pending" not in check.model
    after = PredictiveControl(entry.runtime_data.native)
    with patch("custom_components.climatiq.mpc._read_seed", side_effect=AssertionError):
        await after.load()
    assert after.loaded and after.model == check.model and after.imported == 1
    assert not any(c[0] == "set_hvac_mode" for c in writes)


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_old_meter_observation_does_not_authorize_mpc(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.1", ROOM_ATTRS)
    await refresh(hass, entry)
    await observe(hass, entry, freezer, 360, "22.2")
    assert not writes
    assert entry.runtime_data.data[0]["mpc_decision"]["power_fresh"] is False
    assert entry.runtime_data.mpc_forecast["sources"][0] == "mpc"
    hass.states.async_set(GATE, "off")
    meters(hass)
    await refresh(hass, entry)
    assert entry.runtime_data.mpc_forecast["sources"][0] == "persistence"
    assert not writes


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_mpc_conventional_heating_survives_solver_exception(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.7", ROOM_ATTRS)
    await refresh(hass, entry)
    with (
        patch(
            "custom_components.climatiq.native.control",
            return_value={"index": 0, "from_c": 24, "to_c": 23.5},
        ),
        patch(
            "custom_components.climatiq.mpc_policy.plan",
            side_effect=ValueError("not feasible"),
        ),
    ):
        await observe(hass, entry, freezer, 180, "22.8")
    assert writes == [("set_temperature", {"entity_id": CLIMATE, "temperature": 23.5})]
    assert entry.runtime_data.data[0]["mpc_decision"]["status"] == "fallback"
