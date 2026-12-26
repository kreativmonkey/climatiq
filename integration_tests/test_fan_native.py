"""AC-26 integration contract; run after the optional fan assistant is merged.

Real HA entry/coordinator, service registry and state events; only App transport
and hardware services are synthetic. Readback is always supplied by each test.
No samples, cooldowns or manual pauses are injected into controller internals.
"""

import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq import api

CLIMATE = "climate.synthetic_fan"
ROOM = "sensor.synthetic_fan_room"
GATE = "input_boolean.synthetic_fan_enable"
ROOM_ATTRS = {"device_class": "temperature", "unit_of_measurement": "°C"}
ATTRS = {
    "temperature": 24,
    "current_temperature": 21,
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "temperature_unit": "°C",
    "supported_features": int(
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.FAN_MODE
    ),
    "hvac_modes": ["heat", "off"],
    "fan_modes": ["auto", "20%", "40%", "60%"],
    "fan_mode": "20%",
}
UP = ("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": "40%"})
DOWN = ("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": "20%"})
FAN_FIELDS = {"min_c", "max_c", "setpoint_c", "samples", "assist", "explore"}


@pytest.fixture
async def fan_plant(hass, enable_custom_integrations, freezer, request):
    options = getattr(request, "param", {})
    freezer.move_to(
        dt_util.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
    )
    writes, fan_requests = [], []
    reply = {"value": {"action": "assist", "reason": "stalled"}}

    async def actuator(call):
        writes.append((call.service, dict(call.data)))

    for service in (
        "set_temperature",
        "set_hvac_mode",
        "set_fan_mode",
        "turn_on",
        "turn_off",
    ):
        hass.services.async_register("climate", service, actuator)
    hass.states.async_set(
        CLIMATE, options.get("mode", "heat"), {**ATTRS, **options.get("attrs", {})}
    )
    hass.states.async_set(ROOM, "21.0", ROOM_ATTRS)
    hass.states.async_set(GATE, "on")
    entry = MockConfigEntry(
        domain="climatiq",
        title="Synthetic fan",
        data={
            "name": "Synthetic fan",
            "url": "http://fan-backend.invalid",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "native_control": True,
            "control_enable": GATE,
            "fan_control": True,
            "fan_exploration": False,
            "fan_start_hour": 0,
            "fan_end_hour": 24,
            "fan_max_percent": 40,
            "units": [
                {"climate": CLIMATE, "temperature": ROOM, "min_c": 21.5, "max_c": 22.5}
            ],
            **options.get("config", {}),
        },
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {
                "service": "climatiq",
                "api": 1,
                "setpoint_margin": True,
                "fan": True,
            }
        if path == "assess":
            value = hass.states.get(ROOM)
            comfort = (
                "unknown"
                if value is None or value.state == "unavailable"
                else "within"
                if float(value.state) >= 21.5
                else "below"
            )
            return {"comfort": [comfort], "defrost_per_hour": None}
        if path == "control":
            # Exercise api.control validation; the ordinary planner sends no step.
            return {"request_id": payload["request_id"], "command": None}
        assert path == "fan", path
        assert set(payload) == FAN_FIELDS
        assert payload["min_c"] == 21.5 and payload["max_c"] == 22.5
        assert payload["setpoint_c"] == 24
        assert type(payload["assist"]) is bool and type(payload["explore"]) is bool
        assert isinstance(payload["samples"], list)
        for pair in payload["samples"]:
            assert isinstance(pair, list) and len(pair) == 2
            assert all(type(value) in (float, int) for value in pair)
            assert pair[0] >= 0
        fan_requests.append(copy.deepcopy(payload))
        # A synthetic App observes first; it diagnoses the confirmed stall after
        # the 16-minute report sequence, not from an invented warm-up command.
        if not payload["samples"] or max(pair[0] for pair in payload["samples"]) < 900:
            return {"action": "hold", "reason": "observing"}
        if isinstance(reply["value"], Exception):
            raise reply["value"]
        return copy.deepcopy(reply["value"])

    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert writes == [], "Setup must not adjust a device"
        yield entry, writes, fan_requests, reply


async def refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success, (
        "Fan failures must not break ordinary comfort monitoring"
    )


async def observe(hass, entry, freezer, seconds=240, temperature="21.0"):
    freezer.tick(timedelta(seconds=seconds))
    hass.states.async_set(ROOM, temperature, ROOM_ATTRS)
    # Actual fresh reports, including the gate and device, with no fabricated echo.
    state = hass.states.get(CLIMATE)
    if state is not None:
        hass.states.async_set(CLIMATE, state.state, dict(state.attributes))
    gate = hass.states.get(GATE)
    if gate is not None:
        hass.states.async_set(GATE, gate.state)
    await hass.async_block_till_done()
    await refresh(hass, entry)


async def stalled(hass, plant, freezer, seconds=240):
    entry, _, _, _ = plant
    # Include the initial report even if the implementation starts after setup.
    await refresh(hass, entry)
    for _ in range(4):
        await observe(hass, entry, freezer, seconds=seconds)


async def echo(hass, entry, mode):
    state = hass.states.get(CLIMATE)
    hass.states.async_set(CLIMATE, state.state, {**state.attributes, "fan_mode": mode})
    await hass.async_block_till_done()


async def assisted(hass, plant, freezer):
    entry, writes, requests, _ = plant
    await stalled(hass, plant, freezer)
    assert writes == [UP]
    assert requests and requests[-1]["assist"] is True
    assert requests[-1]["explore"] is False
    await echo(hass, entry, "40%")
    assert CLIMATE not in entry.runtime_data.native.data["paused"], (
        "Owned fan echo must not be a manual override"
    )


async def test_one_step_and_confirmed_echo_do_not_pause_native(
    hass, fan_plant, freezer
):
    entry, writes, requests, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    await refresh(hass, entry)
    assert writes == [UP], "Do not repeatedly step up or jump to 60%"
    assert hass.states.get(CLIMATE).attributes["temperature"] == 24
    assert max(pair[0] for pair in requests[-1]["samples"]) >= 900


async def test_assist_restores_original_fan_after_fifteen_minutes(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    for _ in range(3):
        await observe(hass, entry, freezer)
        assert writes == [UP]
    await observe(hass, entry, freezer, seconds=180)
    assert writes == [UP, DOWN]
    await echo(hass, entry, "20%")
    assert CLIMATE not in entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize("reason", ["stale", "unavailable", "comfort"])
async def test_assist_returns_immediately_when_evidence_ends(
    hass, fan_plant, freezer, reason
):
    entry, writes, _, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    if reason == "stale":
        # Beyond 2.5 learned report intervals of 240 s (one missed report
        # forgiven) the room is no longer fresh.
        freezer.tick(timedelta(seconds=601))
        state = hass.states.get(CLIMATE)
        hass.states.async_set(CLIMATE, state.state, dict(state.attributes))
        hass.states.async_set(GATE, "on")
    else:
        hass.states.async_set(
            ROOM, "21.8" if reason == "comfort" else "unavailable", ROOM_ATTRS
        )
    await refresh(hass, entry)
    if reason == "stale":
        assert writes == [UP]
        assert entry.runtime_data.native.status(CLIMATE) == ("active", None)
        assert entry.runtime_data.room_quality[CLIMATE]["status"] == "last_known"
        freezer.tick(timedelta(seconds=600))
        await refresh(hass, entry)
    assert writes == [UP, DOWN]
    await echo(hass, entry, "20%")
    assert CLIMATE not in entry.runtime_data.native.data["paused"]


async def test_manual_fan_change_supersedes_assistant_and_is_never_overwritten(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    await echo(hass, entry, "60%")
    assert CLIMATE in entry.runtime_data.native.data["paused"]
    for _ in range(5):
        await observe(hass, entry, freezer)
    hass.states.async_set(ROOM, "unavailable", ROOM_ATTRS)
    await refresh(hass, entry)
    assert writes == [UP]
    assert hass.states.get(CLIMATE).attributes["fan_mode"] == "60%"


@pytest.mark.parametrize(
    "fan_plant",
    [
        {"config": {"fan_control": False}},
        {"config": {"fan_max_percent": 20}},
        {"config": {"fan_start_hour": 23, "fan_end_hour": 24}},
        {"attrs": {"supported_features": int(ClimateEntityFeature.TARGET_TEMPERATURE)}},
        {"attrs": {"fan_modes": []}},
        {"attrs": {"fan_modes": ["auto", "low", "high"]}},
        {"attrs": {"fan_modes": ["auto", "20%", "60%"]}},
        {"attrs": {"fan_mode": "auto"}},
        {"mode": "off"},
    ],
    indirect=True,
    ids=[
        "disabled",
        "at-cap",
        "outside-hours",
        "unsupported",
        "no-modes",
        "named-modes",
        "no-safe-step",
        "auto-fan",
        "off",
    ],
)
async def test_disabled_or_unsupported_device_never_gets_a_command(
    hass, fan_plant, freezer
):
    _, writes, _, _ = fan_plant
    await stalled(hass, fan_plant, freezer)
    assert writes == []


@pytest.mark.parametrize("gate", ["off", "unknown", "unavailable"])
async def test_native_gate_blocks_new_fan_assistance(hass, fan_plant, freezer, gate):
    hass.states.async_set(GATE, gate)
    await stalled(hass, fan_plant, freezer)
    assert fan_plant[1] == []


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"action": "assist"},
        {"action": "assist", "reason": 1},
        {"action": "turbo", "reason": "stalled"},
        {"action": "assist", "reason": "stalled", "fan_mode": "60%"},
    ],
)
async def test_invalid_app_data_cannot_trigger_a_fan_service(
    hass, fan_plant, freezer, bad
):
    _, writes, requests, reply = fan_plant
    reply["value"] = bad
    await stalled(hass, fan_plant, freezer)
    assert requests, "Exercise invalid fan responses, not an absent assistant"
    assert writes == []


async def test_app_outage_does_not_change_fan_or_break_native_monitoring(
    hass, fan_plant, freezer
):
    _, writes, requests, reply = fan_plant
    reply["value"] = api.BackendError("synthetic App outage")
    await stalled(hass, fan_plant, freezer)
    assert requests
    assert writes == []


@pytest.mark.parametrize(
    "fan_plant", [{"config": {"fan_exploration": True}}], indirect=True
)
@pytest.mark.parametrize("age", [301, 1740, 1800])
async def test_last_known_cannot_start_fan_assistance_or_probe(
    hass, fan_plant, freezer, age
):
    entry, writes, requests, _ = fan_plant
    await refresh(hass, entry)
    original = hass.states.get(ROOM)
    samples = tuple(entry.runtime_data.samples[CLIMATE])
    requests.clear()
    freezer.tick(timedelta(seconds=age))
    hass.states.async_set(CLIMATE, "heat", ATTRS)
    hass.states.async_set(GATE, "on")
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["status"] == "last_known"
    assert entry.runtime_data.native.status(CLIMATE) == ("active", None)
    assert all(not item["assist"] and not item["explore"] for item in requests)
    assert writes == []
    assert hass.states.get(ROOM) is original
    assert tuple(entry.runtime_data.samples[CLIMATE]) == samples


SWITCH = "switch.synthetic_quiet"


def quiet_plant(kind):
    control = {"kind": kind}
    attrs = {}
    if kind == "switch":
        control["entity"] = SWITCH
    else:
        control["label"] = "silent"
        if kind == "preset":
            attrs.update(
                preset_modes=["none", "silent"],
                preset_mode="none",
                supported_features=ATTRS["supported_features"]
                | int(ClimateEntityFeature.PRESET_MODE),
            )
        else:
            attrs["fan_modes"] = [*ATTRS["fan_modes"], "silent"]
    unit = {
        "climate": CLIMATE,
        "temperature": ROOM,
        "min_c": 21.5,
        "max_c": 22.5,
        "quiet_control": control,
    }
    return {
        "attrs": attrs,
        "config": {"units": [unit], "fan_start_hour": 18, "fan_end_hour": 19},
    }


@pytest.mark.parametrize(
    "fan_plant",
    [quiet_plant(k) for k in ("switch", "preset", "fan_mode")],
    indirect=True,
)
async def test_device_quiet_night(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    kind = entry.data["units"][0]["quiet_control"]["kind"]

    async def actuator(call):
        writes.append((call.service, dict(call.data)))

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("switch", service, actuator)
    hass.services.async_register("climate", "set_preset_mode", actuator)
    hass.states.async_set(SWITCH, "off")

    async def confirm(on):
        if kind == "switch":
            assert writes.pop() == (
                "turn_on" if on else "turn_off",
                {"entity_id": SWITCH},
            )
            hass.states.async_set(SWITCH, "on" if on else "off")
        else:
            key = "preset_mode" if kind == "preset" else "fan_mode"
            label = "silent" if on else "none" if kind == "preset" else "20%"
            assert writes.pop() == ("set_" + key, {"entity_id": CLIMATE, key: label})
            hass.states.async_set(
                CLIMATE, "heat", {**hass.states.get(CLIMATE).attributes, key: label}
            )
        await hass.async_block_till_done()
        data = entry.runtime_data.native.data
        assert data["fan_readback"][CLIMATE]["result"] == "confirmed"
        (sensor,) = hass.data["climatiq"]
        info = hass.states.get(sensor.entity_id).attributes["quiet_control"]
        assert info["state"] is on
        assert info["last_decision"] == (
            "quiet_on_confirmed" if on else "quiet_off_confirmed"
        )
        assert not data["paused"] and not data["pending"]

    for _ in range(5):
        await observe(hass, entry, freezer, temperature="22.2")
        if writes:
            break
    await confirm(True)
    for _ in range(5):
        await observe(hass, entry, freezer, temperature="21.8")
    assert not writes
    assert any(
        s.attributes.get("quiet_control", {}).get("state") is True
        for s in hass.states.async_all("sensor")
    )
    for _ in range(6):
        await observe(hass, entry, freezer)
        if writes:
            break
    await confirm(False)
    if kind == "switch":
        hass.states.async_set(SWITCH, "on")
        await hass.async_block_till_done()
        assert CLIMATE in entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize("fan_plant", [quiet_plant("switch")], indirect=True)
async def test_device_quiet_unavailable(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    hass.states.async_set(SWITCH, "unavailable")
    await stalled(hass, fan_plant, freezer)
    assert not writes
    assert any(
        s.attributes.get("quiet_control", {}).get("kind") == "switch"
        and s.attributes["quiet_control"]["state"] is None
        for s in hass.states.async_all("sensor")
    )


@pytest.mark.parametrize("fan_plant", [quiet_plant("switch")], indirect=True)
async def test_device_quiet_gates(hass, fan_plant, freezer):
    entry, _, _, _ = fan_plant
    hass.states.async_set(SWITCH, "on")
    await refresh(hass, entry)
    fan = entry.runtime_data.native.fan
    profile = {"mode": "heat", "samples": [[0, 21]], "min_c": 21.5}
    with patch.object(fan, "_quiet", return_value=True):
        assert fan._eligible(0, profile, dt_util.utcnow()) == "quiet_feedback"
    fan.inhibited = True
    assert fan._eligible(0, profile, dt_util.utcnow()) == "plant_inhibited"


@pytest.mark.parametrize(
    "fan_plant",
    [
        {
            "config": {
                **quiet_plant("switch")["config"],
                "native_control": False,
                "shadow_control": True,
            }
        }
    ],
    indirect=True,
)
async def test_device_quiet_shadow(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    hass.states.async_set(SWITCH, "off")
    await observe(hass, entry, freezer, temperature="22.2")
    await observe(hass, entry, freezer, temperature="22.2")
    assert entry.runtime_data.data[0]["fan_decision"] == {
        "reason": "shadow",
        "quiet": True,
    }
    assert not writes and hass.states.get(SWITCH).state == "off"


@pytest.mark.parametrize("fan_plant", [quiet_plant("fan_mode")], indirect=True)
async def test_device_quiet_model_fan_anchor(hass, fan_plant, freezer):
    from custom_components.climatiq import quiet

    entry, _, _, _ = fan_plant
    await echo(hass, entry, "silent")
    unit = entry.data["units"][0]
    assert quiet.fan_label(hass.states.get(CLIMATE), unit, entry.data) == "20%"
    assert (
        quiet.fan_label(
            hass.states.get(CLIMATE), unit, {**entry.data, "fan_min_percent": 40}
        )
        == "40%"
    )


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {"units": quiet_plant("switch")["config"]["units"]}}],
    indirect=True,
)
async def test_device_quiet_daytime_assist(hass, fan_plant, freezer):
    entry, writes, requests, reply = fan_plant

    async def actuator(call):
        writes.append((call.service, dict(call.data)))

    hass.services.async_register("switch", "turn_off", actuator)
    hass.states.async_set(SWITCH, "on")
    reply["value"] = {"action": "hold", "reason": "observing"}
    await stalled(hass, fan_plant, freezer)
    assert requests and requests[-1]["assist"] and not writes
    reply["value"] = {"action": "assist", "reason": "stalled"}
    await observe(hass, entry, freezer)
    assert writes == [("turn_off", {"entity_id": SWITCH})]
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done()
    await observe(hass, entry, freezer)
    assert len(writes) == 1
