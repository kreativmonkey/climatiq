"""HA lifecycle, single-writer arbitration and hardware echoes for live MPC."""

from copy import deepcopy
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq.mpc import _room_plans

from integration_tests.test_fan_native import (
    CLIMATE,
    DOWN,
    GATE,
    ROOM,
    ROOM_ATTRS,
    UP,
    assisted,
    echo,
    fan_plant as fan_plant,
    quiet_plant,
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


def test_planned_settings_persist_per_head_through_other_rooms_moves():
    frame = {
        "ts": 123.0,
        "units": [
            {"entity": "climate.a", "fan": 0, "setpoint_c": 22.0, "mode": "off"},
            {"entity": "climate.b", "fan": 40, "setpoint_c": 23.0, "mode": "heat"},
        ],
    }
    plan = {
        "steps": [
            {"index": 1, "change": {"fan": 20}},
            {"index": 0, "change": {"mode": "heat"}},
            {"index": 1, "change": {"setpoint_c": 22.5}},
            {"index": 0, "change": {"setpoint_c": 22.5}},
            {"index": None, "change": {}},
            {"index": 1, "change": {"fan": 40}},
            {"index": 0, "change": {"setpoint_c": 22.0}},
            {"index": None, "change": {}},
        ],
        "rooms_c": [[20 + i / 10, 23 - i / 10] for i in range(8)],
    }
    original = deepcopy(frame)
    traces = _room_plans(frame, plan)
    assert frame == original
    assert traces["climate.a"] == {
        "generated_at": "1970-01-01T00:02:03+00:00",
        "interval_minutes": 15,
        "room_c": [row[0] for row in plan["rooms_c"]],
        "fan_percent": [None] * 8,
        "setpoint_c": [22.0] * 3 + [22.5] * 3 + [22.0] * 2,
        "mode": ["off"] + ["heat"] * 7,
    }
    assert traces["climate.b"] == {
        "generated_at": "1970-01-01T00:02:03+00:00",
        "interval_minutes": 15,
        "room_c": [row[1] for row in plan["rooms_c"]],
        "fan_percent": [20] * 5 + [40] * 3,
        "setpoint_c": [23.0] * 2 + [22.5] * 6,
        "mode": ["heat"] * 8,
    }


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
    (sensor,) = hass.data["climatiq"]
    state = hass.states.get(sensor.entity_id)
    assert "mpc_plan" in state.state_info["unrecorded_attributes"]
    plan = state.attributes["mpc_plan"]
    assert plan["generated_at"] == dt_util.utcnow().isoformat()
    assert plan["interval_minutes"] == 15
    assert plan["fan_percent"][0] == 20
    assert len(plan["fan_percent"]) == len(plan["room_c"]) == 30
    assert all(isinstance(temp, float) for temp in plan["room_c"])
    assert plan["setpoint_c"][0] == 24
    assert plan["mode"] == ["heat"] * 30
    assert state.attributes["mpc_decision"]["day_horizon"] == "forecast_only"
    assert (
        state.attributes["mpc_decision"]["day_horizon_reason"] == "insufficient_history"
    )
    forecast = next(
        s
        for s in hass.states.async_all("sensor")
        if s.attributes.get("climatiq_metric") == "consumption_forecast"
    )
    assert forecast.attributes["sources"][:96] == ["mpc"] * 96
    assert forecast.attributes["profile_seeded_quarters"] == 0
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
        "custom_components.climatiq.core.mpc_policy.plan",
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
    check = PredictiveControl(entry.runtime_data.native, entry.runtime_data.native.host)
    from custom_components.climatiq.learning import _read_seed

    with patch(
        "custom_components.climatiq.mpc._read_seed",
        side_effect=lambda _: _read_seed(path),
    ):
        await check.load()
    assert check.loaded and check.imported == 1 and "pending" not in check.model
    after = PredictiveControl(entry.runtime_data.native, entry.runtime_data.native.host)
    with patch("custom_components.climatiq.mpc._read_seed", side_effect=AssertionError):
        await after.load()
    assert after.loaded and after.model == check.model and after.imported == 1
    assert not any(c[0] == "set_hvac_mode" for c in writes)


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_device_response_diagnostics_and_store_round_trip(
    hass, fan_plant, freezer
):
    from custom_components.climatiq.mpc import PredictiveControl

    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.2", ROOM_ATTRS)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    mpc = native.mpc
    origin = mpc.model["pending"]["origin"]["units"][0]
    assert origin["head_c"] == 21 and origin["head_ts"] <= mpc.meter["ts"]
    for _ in range(3):
        meters(hass)
        await observe(hass, entry, freezer, 300, "22.2")
    assert mpc.model["samples"] == 1
    assert mpc.device_response[CLIMATE]["source"] == ROOM
    decision = entry.runtime_data.data[0]["mpc_decision"]
    assert decision["status"] == "active"
    assert decision["device_response"] == {
        CLIMATE: {"status": "collecting", "pairs": 0, "offset_by_fan": {}}
    }
    await mpc.save()
    saved = await mpc.store.async_load()
    assert saved["device_response"] == mpc.device_response
    after = PredictiveControl(native, native.host)
    await after.load()
    assert after.device_response == mpc.device_response
    # A damaged device record is dropped per device without touching the model.
    damaged = {**saved["device_response"], "climate.other": {"x": 1}}
    await mpc.store.async_save({**saved, "device_response": damaged})
    broken = PredictiveControl(native, native.host)
    await broken.load()
    assert broken.device_response == mpc.device_response
    assert broken.model == after.model and not broken.model_reset
    await mpc.store.async_save({**saved, "device_response": "garbage"})
    broken = PredictiveControl(native, native.host)
    await broken.load()
    assert broken.device_response == {} and broken.model == after.model


def learned_response(kind="deadband"):
    import random

    from custom_components.climatiq.core import device_response as dr

    from integration_tests.test_mpc_device_response import A, plant

    state = {}
    plant(state, random.Random(7), 200, kind=kind)
    state = {CLIMATE: {**state[A], "source": ROOM}}
    if kind == "deadband":
        assert dr.status(state, CLIMATE) == "validated"
        assert dr.residual(state, CLIMATE, 24.0, 22.1, 40) != 0
    else:
        assert dr.status(state, CLIMATE) in ("rejected", "unresolved")
    return state


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_unvalidated_device_response_changes_no_control(hass, fan_plant, freezer):
    """Learned offsets without a validated threshold leave plans and commands alone."""
    from custom_components.climatiq.mpc import PredictiveControl

    entry, writes, _, _ = fan_plant
    learned = learned_response("linear")
    original = PredictiveControl.decide
    compared = []

    async def twice(self, units, command, priority):
        keep = ("native", "host", "config", "store", "_profile_lock")
        before = {k: deepcopy(v) for k, v in vars(self).items() if k not in keep}
        outcomes = []
        for state in ({}, deepcopy(learned)):
            for k, v in deepcopy(before).items():
                setattr(self, k, v)
            self.device_response = state
            selection = await original(
                self, deepcopy(units), deepcopy(command), priority
            )
            decision = {
                k: v for k, v in self.diagnostics.items() if k != "device_response"
            }
            outcomes.append(
                (selection, deepcopy(self.rollout and self.rollout[1]), decision)
            )
        assert outcomes[0] == outcomes[1]
        compared.append(outcomes[1])
        return selection

    with patch.object(PredictiveControl, "decide", twice):
        meters(hass)
        hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
        await refresh(hass, entry)
        await observe(hass, entry, freezer, 240, "22.22")
    assert writes == [DOWN]
    assert any(selection for selection, _, _ in compared)
    mpc = entry.runtime_data.native.mpc
    assert mpc.diagnostics["device_response"][CLIMATE]["status"] == "rejected"
    assert "response_targets" not in mpc.reference_frame["units"][0]


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize("offered", [True, False])
async def test_adapter_accepts_only_offered_response_jumps(
    hass, fan_plant, freezer, offered
):
    entry, writes, _, _ = fan_plant
    mpc = entry.runtime_data.native.mpc
    mpc.device_response = learned_response()
    seen = []

    def jump(model, frame, window, export, **kwargs):
        unit = frame["units"][0]
        targets = unit.get("response_targets", {})
        seen.append(targets)
        if offered:
            target = targets["strong"]
        else:
            target = next(
                v
                for v in (27.5, 28.5, 29.5)
                if {"setpoint_c": v} not in unit["options"]
            )
        return {
            "index": 0,
            "change": {"setpoint_c": target},
            "power_w": [500] * 8,
            "rooms_c": [[22.2]] * 8,
            "steps": [],
            "reason": "more_heat",
            "confidence": 1,
        }

    with patch("custom_components.climatiq.core.mpc_policy.plan", side_effect=jump):
        meters(hass)
        hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
        await refresh(hass, entry)
        await observe(hass, entry, freezer, 240, "22.22")
    targets = seen[-1]
    assert set(targets) <= {"hold", "gentle", "strong"} and "strong" in targets
    assert abs(targets["strong"] - 24) > 1
    setpoints = [w for w in writes if w[0] == "set_temperature"]
    if offered:
        assert setpoints == [
            (
                "set_temperature",
                {"entity_id": CLIMATE, "temperature": targets["strong"]},
            )
        ]
        assert mpc.diagnostics["response_target"] == "strong"
    else:
        assert not setpoints
        assert mpc.diagnostics["reason"] == "planner_error"


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_validated_response_reaches_plan_and_diagnostics(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    mpc = entry.runtime_data.native.mpc
    mpc.device_response = learned_response()
    meters(hass)
    hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
    await refresh(hass, entry)
    await observe(hass, entry, freezer, 240, "22.22")
    assert mpc.diagnostics["status"] == "active"
    assert mpc.diagnostics["device_response"][CLIMATE]["status"] == "validated"
    assert mpc.diagnostics["day_horizon_basis"] == "base_model"
    # The day plan still completes: a learned slope is never extrapolated.
    assert mpc.diagnostics["horizon_hours"] == 24
    assert "horizon_fallback" not in mpc.diagnostics
    (sensor,) = hass.data["climatiq"]
    plan = hass.states.get(sensor.entity_id).attributes["mpc_plan"]
    assert len(plan["drive_k"]) == len(plan["setpoint_c"]) == 30
    assert all(isinstance(v, float) for v in plan["drive_k"])
    assert set(plan["response_targets"]) <= {"hold", "gentle", "strong"}
    assert set(plan["response_targets_used"]) <= set(plan["response_targets"])


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_device_response_failures_never_cost_a_command(hass, fan_plant, freezer):
    from custom_components.climatiq.mpc import PredictiveControl

    entry, writes, _, _ = fan_plant
    boom = RuntimeError("device response")
    with (
        patch(
            "custom_components.climatiq.core.device_response.observe", side_effect=boom
        ),
        patch(
            "custom_components.climatiq.core.device_response.summary", side_effect=boom
        ),
    ):
        meters(hass)
        hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
        await refresh(hass, entry)
        await observe(hass, entry, freezer, 240, "22.22")
        assert writes == [DOWN]
        mpc = entry.runtime_data.native.mpc
        assert mpc.diagnostics["status"] == "active"
        assert mpc.diagnostics["device_response"] == {}
        await mpc.save()
    with patch(
        "custom_components.climatiq.core.device_response.restore", side_effect=boom
    ):
        check = PredictiveControl(
            entry.runtime_data.native, entry.runtime_data.native.host
        )
        await check.load()
    assert check.loaded and check.device_response == {} and check.model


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
    (sensor,) = hass.data["climatiq"]
    assert "mpc_plan" in hass.states.get(sensor.entity_id).attributes
    hass.states.async_set(GATE, "off")
    meters(hass)
    await refresh(hass, entry)
    assert entry.runtime_data.mpc_forecast["sources"][0] == "persistence"
    assert "mpc_plan" not in hass.states.get(sensor.entity_id).attributes
    assert not writes


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize(
    ("entity", "issue"),
    [("sensor.mpc_meter", "power"), ("sensor.mpc_outdoor", "outdoor")],
)
async def test_missing_plan_reports_unavailable_input(hass, fan_plant, entity, issue):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(entity, "unavailable")
    await refresh(hass, entry)
    (sensor,) = hass.data["climatiq"]
    attrs = hass.states.get(sensor.entity_id).attributes
    decision = attrs["mpc_decision"]
    assert decision["status"] == "fallback" and decision["reason"] == "inputs"
    assert decision["input_issue"] == issue
    assert decision["input_entity"] == entity
    assert "mpc_plan" not in attrs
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
            "custom_components.climatiq.ha_host.control",
            return_value={"index": 0, "from_c": 24, "to_c": 23.5},
        ),
        patch(
            "custom_components.climatiq.core.mpc_policy.plan",
            side_effect=ValueError("not feasible"),
        ),
    ):
        await observe(hass, entry, freezer, 180, "22.8")
    assert writes == [("set_temperature", {"entity_id": CLIMATE, "temperature": 23.5})]
    assert entry.runtime_data.data[0]["mpc_decision"]["status"] == "fallback"
    (sensor,) = hass.data["climatiq"]
    assert "mpc_plan" not in hass.states.get(sensor.entity_id).attributes


@pytest.mark.parametrize(
    "fan_plant", [{**PLANT, "config": {**CONFIG, "fan_end_hour": 1}}], indirect=True
)
async def test_quiet_hours_only_allow_decrease(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
    await refresh(hass, entry)
    await observe(hass, entry, freezer, 237, "22.22")
    assert writes == [DOWN]
    await echo(hass, entry, "20%")
    native = entry.runtime_data.native
    await observe(hass, entry, freezer, 903, "22.1")
    with patch.object(native.fan, "_quiet", return_value=False):
        await native.fan._issue(
            CLIMATE,
            "40%",
            {"action": "assist", "before": "20%", "room_c": 22.1},
            dt_util.utcnow(),
            native.snapshot(),
        )
    assert writes == [DOWN]
    assert native.data["pending"] is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_change_interval_forecasts_hold(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
    await refresh(hass, entry)
    await observe(hass, entry, freezer, 237, "22.22")
    assert writes == [DOWN]
    await echo(hass, entry, "20%")
    meters(hass)
    await observe(hass, entry, freezer, 243, "22.3")
    mpc = entry.runtime_data.native.mpc
    assert mpc.diagnostics["reason"] == "hold"
    assert mpc.room_plans()[CLIMATE]["setpoint_c"][:8] == [24] * 8
    assert writes == [DOWN]


def chosen(index, change, temps):
    return {
        "index": index,
        "change": change,
        "rooms_c": [temps] * 8,
        "power_w": [400] * 8,
        "reason": "hold" if not change else "quieter",
        "confidence": 1,
        "steps": [{"index": index, "change": change}]
        + [{"index": None, "change": {}}] * 7,
    }


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize("fan", [True, False])
async def test_mpc_overrides_correction(hass, fan_plant, freezer, fan):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.6", ROOM_ATTRS)
    await refresh(hass, entry)
    plan = chosen(0, {"fan": 20}, [22.4]) if fan else chosen(None, {}, [22.4])
    with (
        patch(
            "custom_components.climatiq.ha_host.control",
            return_value={"index": 0, "from_c": 24, "to_c": 23.5},
        ),
        patch("custom_components.climatiq.core.mpc_policy.plan", return_value=plan),
    ):
        await observe(hass, entry, freezer, 193, "22.61")
    assert writes == ([DOWN] if fan else [])
    decision = entry.runtime_data.native.mpc.diagnostics
    assert decision["overrode_correction"] == {"entity": CLIMATE, "setpoint_c": 23.5}


@pytest.mark.parametrize(
    "fan_plant", [{"config": CONFIG, "attrs": {"temperature": 22}}], indirect=True
)
@pytest.mark.parametrize("recovery", [True, False])
async def test_cold_emergency_at_thirty_minutes(hass, fan_plant, freezer, recovery):
    entry, writes, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    plan = chosen(None, {}, [21.25])
    plan["rooms_c"][1] = [21.5 if recovery else 21.49]
    with (
        patch(
            "custom_components.climatiq.ha_host.control",
            return_value={"index": 0, "from_c": 22, "to_c": 22.5},
        ),
        patch("custom_components.climatiq.core.mpc_policy.plan", return_value=plan),
    ):
        await observe(hass, entry, freezer, 172, "20.98")
    assert writes == (
        []
        if recovery
        else [("set_temperature", {"entity_id": CLIMATE, "temperature": 22.5})]
    )
    assert entry.runtime_data.native.mpc.diagnostics["reason"] == (
        "hold" if recovery else "emergency_correction"
    )


async def test_other_room_move_wins(hass, enable_custom_integrations, freezer):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from integration_tests.test_fan_native import ATTRS
    from custom_components.climatiq import api

    writes = []

    async def actuator(call):
        writes.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", actuator)
    units = []
    for suffix, temp in [("a", "21.1"), ("b", "22.2")]:
        entity = "climate." + suffix
        sensor = "sensor." + suffix
        hass.states.async_set(
            entity, "heat", {**ATTRS, "temperature": 22 if suffix == "a" else 24}
        )
        hass.states.async_set(sensor, temp, ROOM_ATTRS)
        units.append(dict(climate=entity, temperature=sensor, min_c=21.5, max_c=22.5))
    entry = MockConfigEntry(
        domain="climatiq",
        title="Two rooms",
        data={
            **CONFIG,
            "name": "Two rooms",
            "native_control": True,
            "url": "http://backend",
            "units": units,
            "outdoor_humidity": None,
        },
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {"service": "climatiq", "api": 1, "setpoint_margin": True}
        if path == "assess":
            return {"comfort": ["below", "within"], "defrost_per_hour": None}
        return {"request_id": payload["request_id"], "command": None}

    meters(hass)
    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await refresh(hass, entry)
        freezer.tick(137)
        hass.states.async_set("sensor.a", "21.09", ROOM_ATTRS)
        hass.states.async_set("sensor.b", "22.25", ROOM_ATTRS)
        with (
            patch(
                "custom_components.climatiq.ha_host.control",
                return_value={"index": 0, "from_c": 22, "to_c": 22.5},
            ),
            patch(
                "custom_components.climatiq.core.mpc_policy.plan",
                return_value=chosen(1, {"setpoint_c": 23.5}, [21.6, 22.2]),
            ),
        ):
            await refresh(hass, entry)
    assert writes == [{"entity_id": "climate.b", "temperature": 23.5}]


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize("restore", [True, False])
async def test_invalid_model_quarantined(hass, fan_plant, restore, freezer):
    from custom_components.climatiq.mpc import PredictiveControl, sources
    from homeassistant.helpers.storage import Store

    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    mpc = native.mpc
    broken = deepcopy(mpc.model)
    broken["covariance"][0][0] = -1
    if restore:
        await mpc.store.async_save({"sources": sources(entry.data), "model": broken})
        native.mpc = mpc = PredictiveControl(native, native.host)
        await mpc.load()
    else:
        mpc.model = broken
    await observe(hass, entry, freezer, 67, "21.2")
    assert mpc.loaded and mpc.diagnostics["model_reset"] == "model_reset_invalid_state"
    backup = await Store(hass, 1, mpc.store.key + ".invalid").async_load()
    assert backup["model"]["covariance"][0][0] == -1
    await observe(hass, entry, freezer, 63, "21.21")
    await mpc.save()
    assert (await mpc.store.async_load())["model"]["covariance"][0][0] > 0
    assert mpc.diagnostics["status"] == "active"


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_forecast_failure_preserves_profile(hass, fan_plant, caplog):
    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    mpc.history["quarters"] = {"900": [450000, 900]}

    def fail(history, *args):
        history["quarters"]["900"][0] = 0
        raise ValueError("bad sample")

    with patch("custom_components.climatiq.mpc_forecast.forecast", side_effect=fail):
        await mpc.publish()
    assert mpc.history["quarters"] == {"900": [450000, 900]}
    assert "bad sample" in caplog.text
    await mpc.publish()
    assert mpc.forecast


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize("stage", ["observe", "forecast"])
async def test_stop_save_sees_complete_snapshot(hass, fan_plant, stage):
    import asyncio
    import threading

    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def halfway(state, *args):
        key = "samples" if stage == "observe" else "trim_day"
        state[key] = -1
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        state[key] = 0
        return {}

    module = "core.mpc_learning" if stage == "observe" else "mpc_forecast"
    with (
        patch(f"custom_components.climatiq.{module}.{stage}", side_effect=halfway),
        patch.object(
            hass,
            "async_add_executor_job",
            side_effect=lambda fn, *args: loop.run_in_executor(None, fn, *args),
        ),
    ):
        task = asyncio.create_task(refresh(hass, entry))
        try:
            await asyncio.wait_for(started.wait(), 5)
            with patch.object(mpc.store, "async_save") as save_snapshot:
                await mpc.save()
                saved = save_snapshot.await_args.args[0]
            assert saved["model"]["samples"] >= 0
            assert saved["forecast"].get("trim_day", 0) >= 0
        finally:
            release.set()
            await task


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_indefinite_covariance_resets_at_update(hass, fan_plant, freezer):
    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    # Positive diagonal, but negative variance along the intercept + heat axis.
    cov = mpc.model["covariance"]
    cov[0][3] = cov[3][0] = -0.8
    for seconds in (296, 303, 307):
        meters(hass)
        await observe(hass, entry, freezer, seconds, "21.0")
    assert mpc.diagnostics["reason"] == "model_reset_invalid_state"
    meters(hass)
    await observe(hass, entry, freezer, 47, "21.01")
    assert mpc.diagnostics["status"] == "active"
    assert mpc.model["covariance"][0][3] == 0


@pytest.mark.parametrize(
    "fan_plant", [{"config": CONFIG, "attrs": {"temperature": 22}}], indirect=True
)
async def test_stale_meter_cannot_veto_native_correction(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    await observe(hass, entry, freezer, 412, "21.0")
    with (
        patch(
            "custom_components.climatiq.ha_host.control",
            return_value={"index": 0, "from_c": 22, "to_c": 22.5},
        ),
        patch(
            "custom_components.climatiq.core.mpc_policy.plan",
            return_value=chosen(None, {}, [21.6]),
        ),
    ):
        await observe(hass, entry, freezer, 191, "20.98")
    assert writes == [("set_temperature", {"entity_id": CLIMATE, "temperature": 22.5})]
    assert entry.runtime_data.native.mpc.diagnostics["reason"] == "comfort_correction"


@pytest.mark.parametrize(
    "fan_plant", [{"config": CONFIG, "attrs": {"temperature": 22}}], indirect=True
)
@pytest.mark.parametrize("case", ["prediction_missed", "prolonged_cold", "recovered"])
async def test_emergency_uses_observed_recovery(hass, fan_plant, freezer, case):
    entry, writes, _, _ = fan_plant
    cold = case == "prolonged_cold"
    value = "21.1" if cold else "22.7"
    target = 22.5 if cold else 21.5
    command = {"index": 0, "from_c": 22, "to_c": target}
    meters(hass)
    hass.states.async_set(ROOM, value, ROOM_ATTRS)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    with patch(
        "custom_components.climatiq.core.mpc_policy.plan",
        return_value=chosen(None, {}, [22.0]),
    ):
        with patch(
            "custom_components.climatiq.ha_host.control",
            return_value=None if cold else command,
        ):
            await observe(hass, entry, freezer, 129, value)
        if not cold:
            assert mpc.diagnostics["overrode_correction"]["setpoint_c"] == target
        for k, seconds in enumerate([294, 292, 297, 298, 293, 298]):
            meters(hass)
            reading = "22.2" if case == "recovered" and k == 3 else value
            with patch(
                "custom_components.climatiq.ha_host.control",
                return_value=None
                if cold or (case == "recovered" and k in (3, 4))
                else command,
            ):
                await observe(hass, entry, freezer, seconds, reading)
        assert not writes
        meters(hass)
        with patch("custom_components.climatiq.ha_host.control", return_value=command):
            await observe(hass, entry, freezer, 43, value)
    if case == "recovered":
        assert not writes
        assert mpc.diagnostics["overrode_correction"]["setpoint_c"] == target
    else:
        assert writes == [
            ("set_temperature", {"entity_id": CLIMATE, "temperature": target})
        ]
        assert mpc.diagnostics["reason"] == "emergency_correction"
        assert mpc.diagnostics["sub_reason"] == case


@pytest.mark.parametrize(
    "fan_plant", [{"config": CONFIG, "attrs": {"temperature": 22}}], indirect=True
)
@pytest.mark.parametrize(
    ("suggestion", "expected"), [(22.25, 22.25), (24, 22.5), (None, 22.1)]
)
async def test_live_target_from_comfort_learning(
    hass, fan_plant, freezer, suggestion, expected
):
    entry, _, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.03", ROOM_ATTRS)
    await refresh(hass, entry)
    (sensor,) = hass.data["climatiq"]
    preference = {
        **sensor.comfort_preference(),
        "suggested_target_c": suggestion,
        "baseline_target_c": 22.1,
    }
    with patch.object(sensor, "comfort_preference", return_value=preference):
        sensor.comfort_records = [{"climate": CLIMATE, "feedback": "too_cold"}]
        await observe(hass, entry, freezer, 139, "22.04")
    unit = entry.runtime_data.native.mpc.reference_frame["units"][0]
    assert unit["target_c"] == expected
    assert {"setpoint_c": 22.5} in unit["options"]


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {**CONFIG, "economic_control": True}, "attrs": {"temperature": 22}}],
    indirect=True,
)
async def test_replan_requires_measured_preheating(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    window = [{"price": 0.07, "solar_kw": 0}] * 2 + [{"price": 0.7, "solar_kw": 0}] * 6
    with patch("custom_components.climatiq.mpc._price_window", return_value=window):
        with patch(
            "custom_components.climatiq.core.mpc_policy.plan",
            return_value=chosen(0, {"setpoint_c": 22.5}, [22.2]),
        ):
            await observe(hass, entry, freezer, 129, "22.0")
        assert writes == [
            ("set_temperature", {"entity_id": CLIMATE, "temperature": 22.5})
        ]
        state = hass.states.get(CLIMATE)
        hass.states.async_set(
            CLIMATE, "heat", {**state.attributes, "temperature": 22.5}
        )
        await hass.async_block_till_done()
        await observe(hass, entry, freezer, 41, "22.0")
        assert "preheat_price" not in mpc.reference_frame["units"][0]
        await observe(hass, entry, freezer, 116, "22.2")
        assert mpc.reference_frame["units"][0]["preheat_price"] == pytest.approx(0.07)


ASSIST = {"config": CONFIG, "attrs": {"temperature": 22}}


@pytest.mark.parametrize("fan_plant", [ASSIST], indirect=True)
@pytest.mark.parametrize("outcome", ["target", "timeout", "useless"])
async def test_mpc_compares_fan_and_setpoint(hass, fan_plant, freezer, outcome):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "21.65", ROOM_ATTRS)
    await refresh(hass, entry)

    def predict(state, current, actions):
        u = actions[0]
        raised = u["fan"] == 40
        boost = u["setpoint_c"] > 22
        gain = 0.36 if raised and outcome != "useless" else 0.21 if boost else 0
        return {
            "rooms_c": [min(22.1, u["room_c"] + gain)],
            "power_w": 390 + boost * 250 + raised * 30,
            "confidence": 0.95,
        }

    with patch(
        "custom_components.climatiq.core.mpc_learning.predict", side_effect=predict
    ):
        await observe(hass, entry, freezer, 154, "21.66")
    native = entry.runtime_data.native
    options = native.mpc.reference_frame["units"][0]["options"]
    assert {"fan": 40} in options and {"setpoint_c": 22.5} in options
    if outcome == "useless":
        assert writes == [
            ("set_temperature", {"entity_id": CLIMATE, "temperature": 22.5})
        ]
        return
    assert writes == [UP]
    await echo(hass, entry, "40%")
    assert (await native.store.async_load())["fan_owned"]["mpc_target_c"] == 22
    await observe(hass, entry, freezer, 164, "21.82")
    assert writes == [UP]
    if outcome == "target":
        await observe(hass, entry, freezer, 119, "22.01")
    else:
        for seconds in (244, 247, 251):
            meters(hass)
            await observe(hass, entry, freezer, seconds, "21.92")
    assert writes == [UP, DOWN]


@pytest.mark.parametrize("fan_plant", [ASSIST], indirect=True)
@pytest.mark.parametrize(
    "veto",
    [
        "window",
        "noise",
        "draft",
        "defrost",
        "negative",
        "negative_old_meter",
        "ceiling",
        "floor",
    ],
)
async def test_mpc_fan_vetoes(hass, fan_plant, freezer, veto):
    from custom_components.climatiq.mpc import _fan_choices

    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    fan = native.fan
    unit = {**native.mpc.reference_frame["units"][0], "room_c": 21.8}
    now = dt_util.utcnow()
    profile = {"mode": "heat", "setpoint_c": 22}
    assert _fan_choices(native, 0, profile, unit, now) == {40: "40%"}
    if veto in ("noise", "draft"):
        (sensor,) = hass.data["climatiq"]
        sensor.comfort_records.append(
            {
                "climate": CLIMATE,
                "feedback": "too_loud" if veto == "noise" else "draft",
                "at": now.isoformat(),
            }
        )
    if veto == "defrost":
        fan.inhibited = True
    if veto.startswith("negative"):
        key = fan._trial_key(CLIMATE, "20%", "40%", profile)
        fan.ledger["evidence"][key] = {"result": "negative", "attempts": 1}
        if veto == "negative_old_meter":
            fan.watts = None
    config = {**fan.config}
    if veto == "window":
        config["fan_end_hour"] = 1
    if veto == "floor":
        config["fan_min_percent"] = 40
    if veto == "ceiling":
        config["fan_max_percent"] = 20
    with patch.object(fan, "config", config):
        assert not _fan_choices(native, 0, profile, unit, now)


@pytest.mark.parametrize("fan_plant", [ASSIST], indirect=True)
@pytest.mark.parametrize("outcome", ["proven", "useless"])
async def test_mpc_compares_proven_fan_and_setpoint(hass, fan_plant, freezer, outcome):
    """A proven fan level competes with the setpoint and stays until MPC lowers it."""
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "21.65", ROOM_ATTRS)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    rate = 0.0 if outcome == "useless" else 0.36
    native.mpc.fan_response = {
        CLIMATE: {
            "schema": 1,
            "source": ROOM,
            "starts": [],
            "trial": None,
            "results": {"20>40": {"2": [3, rate, 3, 30.0]}},
            "last": None,
        }
    }

    def predict(state, current, actions):
        u = actions[0]
        boost = u["setpoint_c"] > 22
        gain = 0.21 if boost else 0
        return {
            "rooms_c": [min(22.1, u["room_c"] + gain)],
            "power_w": 390 + boost * 250,
            "confidence": 0.95,
        }

    with patch(
        "custom_components.climatiq.core.mpc_learning.predict", side_effect=predict
    ):
        await observe(hass, entry, freezer, 154, "21.66")
        options = native.mpc.reference_frame["units"][0]["options"]
        assert {"fan": 40} in options and {"setpoint_c": 22.5} in options
        if outcome == "useless":
            assert writes == [
                ("set_temperature", {"entity_id": CLIMATE, "temperature": 22.5})
            ]
            return
        assert writes == [UP]
        await echo(hass, entry, "40%")
        assert (await native.store.async_load())["fan_owned"]["action"] == "mpc"
        # After the shared 15-minute interval the planned level is offered
        # for lowering, even below target, and never handed back on a timer.
        for seconds in (244, 247, 251, 240):
            meters(hass)
            await observe(hass, entry, freezer, seconds, "21.92")
            options = native.mpc.reference_frame["units"][0]["options"]
            if {"fan": 20} in options or writes != [UP]:
                break
        if writes == [UP]:
            assert {"fan": 20} in options
            assert native.data["fan_owned"]["action"] == "mpc"
        else:
            assert writes == [UP, DOWN]
            assert native.mpc.diagnostics["change"] == {"fan": 20}


@pytest.mark.parametrize("invalid", [None, "bad", 25])
async def test_conventional_assist_returns_at_lower_limit(
    hass, fan_plant, freezer, invalid
):
    entry, writes, _, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    if invalid is not None:
        entry.runtime_data.native.data["fan_owned"]["mpc_target_c"] = invalid
    await observe(hass, entry, freezer, 127, "21.50")
    assert writes == [UP, DOWN]


@pytest.mark.parametrize("mode", ["native", "shadow", "preview"])
async def test_stored_margins_are_ignored(
    hass, enable_custom_integrations, freezer, mode
):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.climatiq import api
    from integration_tests.test_fan_native import ATTRS
    from app.control import control
    from app.preview import preview
    from app.economy import economy
    from app.fan import plan as fan_plan

    freezer.move_to(dt_util.utcnow().replace(hour=12, minute=0))
    meters(hass)
    hass.states.async_set(ROOM, "21.7", ROOM_ATTRS)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    entry = MockConfigEntry(
        domain="climatiq",
        title="Offset",
        data={
            **CONFIG,
            "name": "Offset",
            "url": "http://backend",
            "outdoor_humidity": None,
            "native_control": mode == "native",
            "shadow_control": mode == "shadow",
            "enable_preview": True,
            "adaptive_range": True,
            "fixed_eur_kwh": 0.3,
            "fan_control": True,
            "fan_start_hour": 0,
            "fan_end_hour": 24,
            "units": [
                {
                    "climate": CLIMATE,
                    "temperature": ROOM,
                    "min_c": 21.5,
                    "max_c": 22.5,
                    "setpoint_margin_c": 3,
                }
            ],
        },
    )
    entry.add_to_hass(hass)
    calls = []

    async def backend(hass, url, path, payload=None, *, headers=None):
        calls.append((path, deepcopy(payload)))
        if path == "health":
            return {
                "service": "climatiq",
                "api": 1,
                "setpoint_margin": True,
                "fan": True,
            }
        if path == "assess":
            return {"comfort": ["within"], "defrost_per_hour": None}
        return {
            "preview": preview,
            "control": control,
            "economy": economy,
            "fan": fan_plan,
        }[path](payload)

    with (
        patch.object(api, "_request", side_effect=backend),
        patch(
            "custom_components.climatiq.core.mpc_policy.plan",
            return_value=chosen(None, {}, [22]),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        coordinator = entry.runtime_data
        for seconds in (230, 223, 236, 227, 235, 242):
            meters(hass)
            await observe(hass, entry, freezer, seconds, "21.7")
        if mode == "native":
            mpc = coordinator.native.mpc
            assert "setpoint_margin_status" not in coordinator.data[0]
            assert {"setpoint_c": 23.5} in mpc.reference_frame["units"][0]["options"]
            with (
                patch(
                    "custom_components.climatiq.core.mpc_policy.plan", return_value={}
                ),
                patch(
                    "custom_components.climatiq.fan_control._evidence",
                    return_value=True,
                ),
            ):
                await observe(hass, entry, freezer, 67, "21.7")
            assert any(path == "fan" for path, _ in calls)
    paths = {path for path, _ in calls}
    assert "assess" in paths
    if mode != "preview":
        assert {"control", "economy"} <= paths
    if mode != "shadow":
        assert "preview" in paths
    assert all("margin" not in repr(payload) for _, payload in calls)


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_home_preference_survives_away_clamping(hass, fan_plant):
    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    (sensor,) = hass.data["climatiq"]
    mpc.return_bands[CLIMATE] = {
        "home_min_c": 21.5,
        "home_max_c": 22.5,
        "resume_ts": mpc.meter["ts"] + 1800,
    }
    p = {
        "samples": [[0, 20.0]],
        "mode": "heat",
        "min_c": 19,
        "max_c": 21,
        "setpoint_c": 22,
    }
    with patch.object(
        sensor, "comfort_preference", return_value={"suggested_target_c": 22.3}
    ):
        unit = mpc._frame([p])["units"][0]
    assert unit["target_c"] == 21
    assert unit["return_band"]["home_target_c"] == 22.3


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_mpc_preference_cache_tracks_feedback_bands_and_time(
    hass, fan_plant, freezer
):
    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    mpc = entry.runtime_data.native.mpc
    (sensor,) = hass.data["climatiq"]
    p = {
        "samples": [[0, 21.8]],
        "mode": "heat",
        "min_c": 21.4,
        "max_c": 22.6,
        "setpoint_c": 22,
    }
    with patch.object(
        sensor,
        "comfort_preference",
        side_effect=[{"suggested_target_c": v} for v in (22, 22.3, 22.1, 21.9, 22.2)],
    ) as read:

        def target():
            return mpc._frame([p])["units"][0]["target_c"]

        assert target() == 22
        freezer.tick(32)
        assert target() == 22
        assert read.call_count == 1
        sensor.comfort_records = [{"climate": CLIMATE, "feedback": "too_cold"}]
        assert target() == 22.3
        assert target() == 22.3
        p["max_c"] = 22.4
        assert target() == 22.1
        sensor.comfort_storage_valid = False
        assert target() == 21.9
        freezer.tick(3 * 3600 + 5)
        assert target() == 22.2
        assert read.call_count == 5


@pytest.mark.parametrize(
    "fan_plant",
    [
        {
            **quiet_plant("fan_mode"),
            "attrs": {
                **quiet_plant("fan_mode")["attrs"],
                "temperature": 21.5,
                "min_temp": 21.5,
            },
            "config": {**quiet_plant("fan_mode")["config"], **CONFIG},
        }
    ],
    indirect=True,
)
async def test_device_quiet_mpc_live(hass, fan_plant, freezer):
    from custom_components.climatiq.mpc import sources

    entry, writes, _, _ = fan_plant
    original = dict(entry.data["units"][0])
    del original["quiet_control"]
    assert sources(entry.data) == sources({**entry.data, "units": [original]})
    meters(hass)
    hass.states.async_set(ROOM, "22.1", ROOM_ATTRS)
    await refresh(hass, entry)
    for _ in range(5):
        assert not writes
        meters(hass)
        await observe(hass, entry, freezer, 240, "22.1")
    native = entry.runtime_data.native
    assert native.mpc.diagnostics["change"] == {"quiet": True}
    assert writes == [("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": "silent"})]
    await echo(hass, entry, "silent")
    assert native.data["fan_readback"][CLIMATE]["result"] == "confirmed"
