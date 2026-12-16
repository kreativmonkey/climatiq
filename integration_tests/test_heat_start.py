"""Synthetic HA lifecycle regressions for explicitly authorized heating starts.

Only the HTTP transport and climate service are mocked. Normal control responses
come from the real app.control planner; forged-response cases test the HA veto.
No device readback is fabricated by the mock service: tests must supply it.
Heating starts use separate temperature and HVAC-mode services on every device.
"""

import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from app.control import control
from custom_components.climatiq import api

CLIMATE = "climate.heat_start_test"
ROOM = "sensor.heat_start_room"
OTHER = "climate.other_heat_start"
ATTRS = {
    "temperature": 20,
    "current_temperature": 20,
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "supported_features": 1,
    "hvac_modes": ["heat", "off"],
}
ROOM_ATTRS = {"device_class": "temperature", "unit_of_measurement": "°C"}


@pytest.fixture
async def heat_plant(hass, enable_custom_integrations, request):
    options = getattr(request, "param", {})
    writes, requests, responses = [], [], []
    override = {}
    attrs = {**ATTRS, **options.get("attrs", {})}

    async def set_temperature(call):
        writes.append((call.service, dict(call.data)))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    hass.services.async_register("climate", "set_hvac_mode", set_temperature)
    hass.states.async_set(CLIMATE, "off", attrs)
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    unit = {
        "climate": CLIMATE,
        "temperature": ROOM,
        "min_c": 21.5,
        "max_c": 23,
        **options.get("unit", {}),
    }
    units = [unit]
    if options.get("other_mode"):
        hass.states.async_set(OTHER, options["other_mode"], ATTRS)
        hass.states.async_set("sensor.other_heat_room", "22", ROOM_ATTRS)
        units.append(
            {**unit, "climate": OTHER, "temperature": "sensor.other_heat_room"}
        )
    data = {
        "name": "Synthetic heating start",
        "url": "http://backend.invalid",
        "outdoor_temperature": None,
        "outdoor_humidity": None,
        "native_control": True,
        "shadow_control": options.get("shadow", False),
        "units": units,
    }
    # Omission separately exercises the backward-compatible default [].
    if options.get("permission", True) is not None:
        data["automatic_heat"] = options.get("permission", [CLIMATE])
        if data["automatic_heat"] is True:
            data["automatic_heat"] = [CLIMATE]
    entry = MockConfigEntry(
        domain="climatiq", title="Synthetic heating start", data=data
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {"service": "climatiq", "api": 1, "setpoint_margin": True}
        if path == "assess":
            return {"comfort": ["below"] * len(units), "defrost_per_hour": None}
        assert path == "control"
        requests.append(copy.deepcopy(payload))
        result = control(copy.deepcopy(payload))
        responses.append(copy.deepcopy(result))
        if "command" in override:
            result = {
                "request_id": payload["request_id"],
                "command": override["command"],
            }
        return result

    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert writes == []
        yield entry, writes, requests, responses, override


def seed_cold(entry, evidence=((360, 20), (180, 20), (0, 20))):
    now = dt_util.utcnow()
    samples = entry.runtime_data.samples[CLIMATE]
    samples.clear()
    samples.extend(
        (now - timedelta(seconds=age), temperature) for age, temperature in evidence
    )


async def refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def expected_command(target=22.5, current=20):
    return {"index": 0, "from_c": current, "to_c": target, "hvac_mode": "heat"}


def temperature_write(target=22.5):
    return "set_temperature", {"entity_id": CLIMATE, "temperature": target}


def mode_write():
    return "set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "heat"}


async def prepare_heat(hass, heat_plant, target=22.5):
    """Request a start, but never invent the device's phase-one readback."""
    entry, writes, requests, responses, _ = heat_plant
    current = hass.states.get(CLIMATE).attributes["temperature"]
    seed_cold(entry)
    await refresh(hass, entry)
    assert requests[-1]["units"][0].get("allow_heat_start") is True
    assert requests[-1]["units"][0]["blocked"] is False
    assert responses[-1]["command"] == expected_command(target, current)
    if current != target:
        assert writes == [temperature_write(target)]
        assert entry.runtime_data.native.data["pending"]["settings"][:2] == [
            "off",
            target,
        ]
    else:
        assert writes == [mode_write()]
        assert entry.runtime_data.native.data["pending"]["settings"][:2] == [
            "heat",
            target,
        ]
    return entry.runtime_data.native


async def start_heat(hass, heat_plant, target=22.5):
    entry, writes, requests, _, _ = heat_plant
    current = hass.states.get(CLIMATE).attributes["temperature"]
    controller = await prepare_heat(hass, heat_plant, target)
    if current != target:
        # An extra poll while still off/current must never send a mode command.
        await refresh(hass, entry)
        assert writes == [temperature_write(target)]
        assert requests[-1]["units"][0]["blocked"] is True
        assert controller.data["pending"]["settings"][:2] == ["off", target]
        hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": target})
        await hass.async_block_till_done()
        assert controller.data["pending"] is None
        await refresh(hass, entry)
        assert writes == [temperature_write(target), mode_write()]
    assert controller.data["pending"]["settings"][:2] == ["heat", target]
    return controller


@pytest.mark.parametrize(
    "heat_plant,target",
    [({}, 22.5), ({"unit": {"step_override_c": 1.0}}, 23.0)],
    indirect=["heat_plant"],
)
async def test_heat_start_real_backend_rounds_comfort_midpoint_up(
    hass, heat_plant, target
):
    controller = await start_heat(hass, heat_plant, target)
    assert controller.data["pending"]["settings"][:2] == ["heat", target]
    assert (await controller.store.async_load())["pending"] == controller.data[
        "pending"
    ]


@pytest.mark.parametrize(
    "heat_plant", [{"attrs": {"temperature": 22.5}}], indirect=True
)
async def test_heat_start_at_existing_target_uses_only_mode_service(hass, heat_plant):
    entry, writes, _, _, _ = heat_plant
    controller = await start_heat(hass, heat_plant)
    assert writes == [mode_write()]
    assert controller.data["pending"]["settings"][:2] == ["heat", 22.5]
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert controller.data["pending"] is None
    await refresh(hass, entry)
    assert writes == [mode_write()]


@pytest.mark.parametrize("mode,target", [("off", 22.0), ("heat", 22.5), ("cool", 22.5)])
async def test_heat_start_wrong_phase_one_readback_never_sends_mode(
    hass, heat_plant, freezer, mode, target
):
    entry, writes, _, _, _ = heat_plant
    controller = await prepare_heat(hass, heat_plant)
    hass.states.async_set(CLIMATE, mode, {**ATTRS, "temperature": target})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes == [temperature_write()]
    freezer.tick(timedelta(seconds=91))
    # Even a late correct off/target echo must not resurrect the failed start.
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    await hass.async_block_till_done()
    seed_cold(entry)
    await refresh(hass, entry)
    assert controller.data["pending"] is None
    assert writes == [temperature_write()]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    seed_cold(entry)
    await refresh(hass, entry)
    assert writes == [temperature_write()]


async def test_heat_start_without_phase_one_echo_never_sends_mode(
    hass, heat_plant, freezer
):
    entry, writes, requests, _, _ = heat_plant
    controller = await prepare_heat(hass, heat_plant)
    for _ in range(3):
        await refresh(hass, entry)
        assert writes == [temperature_write()]
        assert controller.data["pending"]["settings"][:2] == ["off", 22.5]
        assert requests[-1]["units"][0]["blocked"] is True
    freezer.tick(timedelta(seconds=91))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    seed_cold(entry)
    await refresh(hass, entry)
    assert controller.data["pending"] is None
    assert writes == [temperature_write()]


async def test_heat_start_phase_two_requires_room_to_remain_cold(hass, heat_plant):
    entry, writes, _, _, _ = heat_plant
    await prepare_heat(hass, heat_plant)
    hass.states.async_set(ROOM, "22.4", ROOM_ATTRS)
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes == [temperature_write()]


async def test_heat_start_requires_mode_and_target_readback_and_pending_blocks(
    hass, heat_plant, freezer
):
    entry, writes, requests, _, _ = heat_plant
    controller = await start_heat(hass, heat_plant)
    await refresh(hass, entry)
    assert len(writes) == 2
    assert requests[-1]["units"][0]["blocked"] is True
    assert controller.data["pending"] is not None
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert controller.data["pending"] is None
    assert controller.data["readback"][CLIMATE]["result"] == "confirmed"
    assert CLIMATE not in controller.data["paused"]
    assert (await controller.store.async_load())["readback"][CLIMATE][
        "result"
    ] == "confirmed"
    await refresh(hass, entry)
    assert len(writes) == 2
    # Both phases belong to one start. The next unrelated command must still
    # respect the controller's minimum pause after completion/readback.
    freezer.tick(timedelta(minutes=14))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    seed_cold(entry)
    await refresh(hass, entry)
    assert len(writes) == 2
    assert requests[-1]["units"][0]["blocked"] is True


@pytest.mark.parametrize("mode,target", [("off", 22.5), ("heat", 23.0), ("cool", 22.5)])
async def test_heat_start_wrong_readback_blocks_retry(
    hass, heat_plant, freezer, mode, target
):
    entry, writes, _, _, _ = heat_plant
    controller = await start_heat(hass, heat_plant)
    hass.states.async_set(CLIMATE, mode, {**ATTRS, "temperature": target})
    await hass.async_block_till_done()
    # A previous phase-one confirmation is not confirmation of the heating mode.
    assert (
        controller.data["pending"] is not None or CLIMATE in controller.data["paused"]
    )
    freezer.tick(timedelta(seconds=91))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    seed_cold(entry)
    await refresh(hass, entry)
    assert len(writes) == 2
    assert controller.data["pending"] is None
    assert controller.status(CLIMATE)[0] in ("paused", "blocked", "disconnected")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    seed_cold(entry)
    await refresh(hass, entry)
    assert len(writes) == 2


async def test_manual_off_after_confirmed_start_survives_reload_and_pause_expiry(
    hass, heat_plant, freezer
):
    entry, writes, requests, _, _ = heat_plant
    controller = await start_heat(hass, heat_plant)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert controller.data["pending"] is None
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    # A user explicitly switching off must not be re-armed by a 30-min timer.
    freezer.tick(timedelta(minutes=31))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    seed_cold(entry)
    await refresh(hass, entry)
    assert len(writes) == 2
    assert entry.runtime_data.native is not None
    unit = requests[-1]["units"][0]
    assert unit["blocked"] or unit.get("allow_heat_start") is not True
    assert hass.states.get(CLIMATE).state == "off"


@pytest.mark.parametrize(
    "heat_plant",
    [{"permission": None}, {"permission": []}, {"permission": [OTHER]}],
    indirect=True,
)
async def test_heat_start_without_exact_opt_in_never_switches(hass, heat_plant):
    entry, writes, requests, responses, _ = heat_plant
    seed_cold(entry)
    await refresh(hass, entry)
    assert writes == []
    assert requests[-1]["units"][0].get("allow_heat_start") is not True
    assert responses[-1]["command"] is None


@pytest.mark.parametrize(
    "evidence",
    [
        ((240, 20), (120, 20), (0, 20)),
        ((360, 20), (30, 20), (0, 20)),
        ((360, 20), (180, 22), (0, 20)),
        ((0, 20),),
    ],
)
async def test_heat_start_rejects_short_gapped_or_interrupted_cold(
    hass, heat_plant, evidence
):
    entry, writes, _, responses, _ = heat_plant
    seed_cold(entry, evidence)
    await refresh(hass, entry)
    assert writes == []
    assert responses[-1]["command"] is None


@pytest.mark.parametrize(
    "heat_plant",
    [
        {"attrs": {"hvac_modes": ["heat"]}},
        {"attrs": {"hvac_modes": ["off"]}},
        {"attrs": {"supported_features": 0}},
        {"attrs": {"temperature": 20.25}},
        {"attrs": {"max_temp": 22}},
        {"unit": {"max_c": 29}},
        {"unit": {"temperature": None}},
        {"other_mode": "cool"},
    ],
    indirect=True,
)
async def test_heat_start_device_profile_limits_and_mode_conflicts(hass, heat_plant):
    entry, writes, _, responses, _ = heat_plant
    seed_cold(entry)
    await refresh(hass, entry)
    assert writes == []
    assert all(response["command"] is None for response in responses)


async def test_heat_start_stale_external_sensor_never_switches(
    hass, heat_plant, freezer
):
    entry, writes, requests, _, _ = heat_plant
    freezer.tick(timedelta(seconds=301))
    seed_cold(entry)
    await refresh(hass, entry)
    assert writes == []
    unit = requests[-1]["units"][0]
    assert unit["blocked"] or unit.get("allow_heat_start") is not True


@pytest.mark.parametrize("value", ["unknown", "unavailable", "not-a-temperature"])
async def test_heat_start_invalid_external_sensor_never_switches(
    hass, heat_plant, value
):
    entry, writes, _, _, _ = heat_plant
    hass.states.async_set(ROOM, value, ROOM_ATTRS)
    seed_cold(entry)
    await refresh(hass, entry)
    assert writes == []


@pytest.mark.parametrize(
    "command",
    [
        {"index": 0, "from_c": 20, "to_c": 22.0, "hvac_mode": "heat"},
        {"index": 0, "from_c": 20, "to_c": 30, "hvac_mode": "heat"},
        {"index": 0, "from_c": 20, "to_c": 22.25, "hvac_mode": "heat"},
        {"index": 0, "from_c": 19, "to_c": 22.5, "hvac_mode": "heat"},
        {"index": 0, "from_c": 20, "to_c": 22.5, "hvac_mode": "cool"},
        {"index": 1, "from_c": 20, "to_c": 22.5, "hvac_mode": "heat"},
        {"index": True, "from_c": 20, "to_c": 22.5, "hvac_mode": "heat"},
        {"index": 0, "from_c": 20, "to_c": 22.5},
    ],
)
async def test_heat_start_forged_backend_command_never_switches(
    hass, heat_plant, command
):
    entry, writes, requests, _, override = heat_plant
    override["command"] = command
    seed_cold(entry)
    await refresh(hass, entry)
    assert requests
    assert writes == []


@pytest.mark.parametrize("heat_plant", [{"permission": []}], indirect=True)
async def test_heat_start_forged_valid_command_cannot_bypass_permission(
    hass, heat_plant
):
    entry, writes, requests, _, override = heat_plant
    override["command"] = expected_command()
    seed_cold(entry)
    await refresh(hass, entry)
    assert requests[-1]["units"][0].get("allow_heat_start") is not True
    assert writes == []


@pytest.mark.parametrize("boundary", ["short_evidence", "stale_sensor"])
async def test_forged_valid_start_still_requires_local_evidence(
    hass, heat_plant, freezer, boundary
):
    entry, writes, requests, _, override = heat_plant
    override["command"] = expected_command()
    if boundary == "stale_sensor":
        freezer.tick(timedelta(seconds=301))
        seed_cold(entry)
    else:
        seed_cold(entry, ((240, 20), (120, 20), (0, 20)))
    await refresh(hass, entry)
    assert requests
    assert writes == []


@pytest.mark.parametrize("heat_plant", [{"shadow": True}], indirect=True)
async def test_shadow_heat_start_never_constructs_native_controller_or_switches(
    hass, heat_plant
):
    entry, writes, requests, _, _ = heat_plant
    seed_cold(entry)
    await refresh(hass, entry)
    assert requests
    assert writes == []
    assert entry.runtime_data.native is None


async def test_manual_off_needs_explicit_resume_after_timeout(
    hass, heat_plant, freezer
):
    entry, writes, _, _, _ = heat_plant
    controller = await start_heat(hass, heat_plant)
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=40))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    seed_cold(entry)
    await refresh(hass, entry)
    state, token = controller.status(CLIMATE)
    assert state == "paused"
    assert len(writes) == 2
    await controller.resume(CLIMATE, token)
    assert len(writes) == 2
    await refresh(hass, entry)
    assert writes == [temperature_write(), mode_write(), mode_write()]


async def test_heat_start_does_not_double_count_shared_sensor(hass, heat_plant):
    from custom_components.climatiq.native import _permit_starts

    first = {"climate": CLIMATE, "temperature": ROOM}
    second = {"climate": OTHER, "temperature": ROOM}
    profiles = [{"mode": "off"}, {"mode": "heat"}]
    _permit_starts(
        hass, {"units": [first, second], "automatic_heat": [CLIMATE]}, profiles
    )
    assert "allow_heat_start" not in profiles[0]


@pytest.mark.parametrize("enabled", ["off", "unknown", "unavailable", None])
async def test_gate_revoked_between_start_phases_prevents_mode(
    hass, heat_plant, enabled
):
    entry, writes, _, _, _ = heat_plant
    guard = "input_boolean.test_enable"
    hass.states.async_set(guard, "on")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "control_enable": guard}
    )
    await prepare_heat(hass, heat_plant)
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    if enabled is None:
        hass.states.async_remove(guard)
    else:
        hass.states.async_set(guard, enabled)
    await refresh(hass, entry)
    assert writes == [temperature_write()]
    assert entry.runtime_data.native.status(CLIMATE)[0] == "disconnected"


async def test_start_logs_mode_and_only_confirmed_phases_once(hass, heat_plant):
    import json

    entry, _, _, _, _ = heat_plant
    transport = api._request
    with patch.object(api, "_request", side_effect=transport) as requests:
        await start_heat(hass, heat_plant)
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
        await hass.async_block_till_done()
        await refresh(hass, entry)
        await refresh(hass, entry)
    headers = [
        c.kwargs["headers"] for c in requests.await_args_list if c.args[2] == "control"
    ]
    assert all(h["X-ClimatIQ-Mode"] == "native" for h in headers)
    readbacks = [
        json.loads(h["X-ClimatIQ-Readback"])[0]
        for h in headers
        if "X-ClimatIQ-Readback" in h
    ]
    assert [r["action"] for r in readbacks] == ["prepare_heat", "start_heat"]
    assert all(r["result"] == "confirmed" and r["unit"] == 1 for r in readbacks)
    assert CLIMATE not in str(headers)


def feedback_sensor(hass):
    return next(sensor for sensor in hass.data["climatiq"] if sensor.climate == CLIMATE)


async def comfort_feedback(hass, feedback="too_cold", **data):
    await hass.services.async_call(
        "climatiq",
        "feedback",
        {
            "entity_id": feedback_sensor(hass).entity_id,
            "feedback": feedback,
            "confirmed": True,
            **data,
        },
        blocking=True,
    )
    await hass.async_block_till_done()


async def set_feedback_room(hass, entry, value="21.95"):
    hass.states.async_set(ROOM, value, ROOM_ATTRS)
    await refresh(hass, entry)


async def test_confirmed_cold_feedback_starts_heat_inside_band(hass, heat_plant):
    entry, writes, _, responses, _ = heat_plant
    await set_feedback_room(hass, entry)
    assert writes == []

    await comfort_feedback(hass, request_heat=True)
    assert writes == [temperature_write()]
    assert responses[-1]["command"] is None

    await comfort_feedback(hass, request_heat=True)
    await refresh(hass, entry)
    assert writes == [temperature_write()]
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes == [temperature_write(), mode_write()]

    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await comfort_feedback(hass, request_heat=True)
    await refresh(hass, entry)
    assert writes == [temperature_write(), mode_write()]


@pytest.mark.parametrize("cancel", ["comfortable", "too_warm", "discard"])
async def test_feedback_cancellation_prevents_mode_switch(
    hass, heat_plant, freezer, cancel
):
    entry, writes, _, _, _ = heat_plant
    await set_feedback_room(hass, entry)
    await comfort_feedback(hass, request_heat=True)
    assert writes == [temperature_write()]

    if cancel == "discard":
        sensor = feedback_sensor(hass)
        await hass.services.async_call(
            "climatiq",
            "discard_feedback",
            {
                "entity_id": sensor.entity_id,
                "record_id": sensor.extra_state_attributes["comfort_feedback_last_id"],
            },
            blocking=True,
        )
    else:
        await comfort_feedback(hass, feedback=cancel)

    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes == [temperature_write()]

    # Cooldown is still in effect after the cancellation. At fourteen
    # minutes the new vote is outside feedback deduplication.
    freezer.tick(timedelta(minutes=14))
    await set_feedback_room(hass, entry)
    await comfort_feedback(hass, request_heat=True)
    await refresh(hass, entry)
    assert writes == [temperature_write()]


async def test_feedback_without_heat_request_only_records_vote(hass, heat_plant):
    entry, writes, _, _, _ = heat_plant
    await set_feedback_room(hass, entry)
    await comfort_feedback(hass)
    await refresh(hass, entry)
    assert feedback_sensor(hass).extra_state_attributes["comfort_feedback_last_id"]
    assert writes == []


@pytest.mark.parametrize("boundary", ["stale", "upper_bound", "paused"])
async def test_feedback_heat_respects_local_start_guards(
    hass, heat_plant, freezer, boundary
):
    entry, writes, _, _, _ = heat_plant
    await set_feedback_room(hass, entry, "23" if boundary == "upper_bound" else "21.95")
    if boundary == "stale":
        freezer.tick(timedelta(seconds=301))
    if boundary == "paused":
        hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 20.5})
        await hass.async_block_till_done()
        await refresh(hass, entry)
        assert entry.runtime_data.native.status(CLIMATE)[0] == "paused"

    await comfort_feedback(hass, request_heat=True)
    await refresh(hass, entry)
    assert writes == []


@pytest.mark.parametrize("heat_plant", [{"permission": []}], indirect=True)
async def test_feedback_heat_requires_automatic_start_permission(hass, heat_plant):
    entry, writes, _, _, _ = heat_plant
    await set_feedback_room(hass, entry)
    await comfort_feedback(hass, request_heat=True)
    await refresh(hass, entry)
    assert writes == []


async def test_observation_does_not_swallow_direct_request_or_cancellation(
    hass, heat_plant
):
    entry, writes, *_ = heat_plant
    await set_feedback_room(hass, entry)
    await comfort_feedback(hass, "comfortable")
    await comfort_feedback(hass)
    await comfort_feedback(hass, request_heat=True)
    assert writes == [temperature_write()]
    await comfort_feedback(hass, "comfortable")
    assert "heat_request" not in feedback_sensor(hass).extra_state_attributes
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes == [temperature_write()]


async def test_expired_preparation_cannot_restart_a_feedback_request(
    hass, heat_plant, freezer
):
    entry, writes, *_ = heat_plant
    await set_feedback_room(hass, entry)
    await comfort_feedback(hass, request_heat=True)
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    await set_feedback_room(hass, entry, "22.51")
    freezer.tick(timedelta(minutes=16))
    await set_feedback_room(hass, entry)
    assert writes == [temperature_write()]
