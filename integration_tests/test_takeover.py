"""Public HA takeover acceptance with real App logic and synthetic actuators.

Only the HTTP transport is replaced: assessment, preview, command planning,
HA configuration, coordinator, readback and persistence run their real code.
Time advances through actual sensor reports; no controller/sample state is seeded.
"""

import copy
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from app import server
from custom_components.climatiq import api

DEVICES = tuple(f"climate.acceptance_{index}" for index in range(5))
SOURCES = (
    "sensor.acceptance_shared",
    "sensor.acceptance_shared",
    "sensor.acceptance_middle",
    "sensor.acceptance_off_a",
    "sensor.acceptance_off_b",
)
TEMPERATURES = dict(zip(SOURCES, (19, 19, 22, 19, 19), strict=True))
SENSOR_ATTRS = {"device_class": "temperature", "unit_of_measurement": "°C"}
DEVICE_ATTRS = {
    "temperature": 22,
    "current_temperature": 19,
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "supported_features": 1,
    "fan_mode": "low",
}


def report_temperatures(hass):
    # Reporting the shared source once must feed both rooms, not two votes.
    for source, value in TEMPERATURES.items():
        hass.states.async_set(source, str(value), SENSOR_ATTRS)


def attributes(hass, entry):
    return {
        sensor.climate: hass.states.get(sensor.entity_id).attributes
        for sensor in hass.data["climatiq"]
        if sensor.coordinator.config_entry is entry
    }


async def refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success


async def observe(hass, entry, freezer, seconds=120):
    freezer.tick(timedelta(seconds=seconds))
    report_temperatures(hass)
    await hass.async_block_till_done()
    await refresh(hass, entry)


async def reconfigure(hass, entry, *, native, confirm=True):
    """Use public flow steps and the actual unload/setup, never update entry.data."""
    result = await hass.config_entries.flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert not result.get("errors")
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow,
        {
            "url": "http://acceptance-backend",
            "name": "Acceptance plant",
            "native_control": native,
            "shadow_control": not native,
        },
    )
    for index, unit in enumerate(entry.data["units"]):
        assert result["step_id"] == "room", (index, result)
        result = await hass.config_entries.flow.async_configure(
            flow,
            {
                "temperature": unit["temperature"],
                "min_c": unit["min_c"],
                "max_c": unit["max_c"],
            },
        )
        assert not result.get("errors"), (index, result)
    if native:
        assert result["step_id"] == "native_confirm"
        assert entry.data.get("native_control") is False
        assert entry.data["shadow_control"] is True
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": False}
        )
        assert result["errors"] == {
            "confirm_other_controllers_disabled": "native_confirmation_required"
        }
        assert entry.data.get("native_control") is False
        if not confirm:
            hass.config_entries.flow.async_abort(flow)
            return result
        result = await hass.config_entries.flow.async_configure(
            flow, {"confirm_other_controllers_disabled": True}
        )
    assert result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.data["native_control"] is native
    assert entry.data["shadow_control"] is (not native)


@pytest.fixture
async def takeover(hass, enable_custom_integrations, freezer, request):
    option = getattr(request, "param", False)
    extended = option is True
    writes, wire = [], []

    async def actuator(call):
        writes.append((call.service, dict(call.data), dt_util.utcnow()))
        if call.service == "set_temperature" and option != "no-readback":
            entity = call.data["entity_id"]
            state = hass.states.get(entity)
            hass.states.async_set(
                entity,
                state.state,
                {
                    **state.attributes,
                    "temperature": call.data["temperature"],
                },
            )

    for name in (
        "set_temperature",
        "set_hvac_mode",
        "set_fan_mode",
        "turn_on",
        "turn_off",
    ):
        hass.services.async_register("climate", name, actuator)
    for index, entity in enumerate(DEVICES):
        hass.states.async_set(
            entity,
            "heat" if index < 3 else "off",
            {
                **DEVICE_ATTRS,
                "temperature": 24 if extended and index < 2 else 22,
            },
        )
    report_temperatures(hass)
    units = [
        {
            "climate": entity,
            "temperature": SOURCES[index],
            "slot": index,
            "min_c": 20,
            "max_c": 24,
        }
        for index, entity in enumerate(DEVICES)
    ]
    if extended:
        units[0]["setpoint_margin_c"] = 1.0
    entry = MockConfigEntry(
        domain="climatiq",
        title="Acceptance plant",
        data={
            "name": "Acceptance plant",
            "url": "http://acceptance-backend",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "native_control": False,
            "shadow_control": True,
            "units": units,
        },
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        assert url == "http://acceptance-backend"
        wire.append((path, copy.deepcopy(payload)))
        if path == "health":
            return {"service": "climatiq", "api": 1, "setpoint_margin": True}
        # Round-trip JSON like the HTTP transport; use the real public App functions.
        body = json.loads(json.dumps(payload, allow_nan=False))
        assert "climate." not in json.dumps(body) and "sensor." not in json.dumps(body)
        return {
            "assess": server.assess,
            "control": server.control,
            "preview": server.preview,
        }[path](body)

    with patch.object(api, "_request", side_effect=backend):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert writes == []
        yield entry, writes, wire, extended


@pytest.mark.parametrize(
    "takeover",
    [False, True],
    indirect=True,
    ids=["half-degree", "optional-device-margin"],
)
async def test_five_unit_shadow_native_readback_restart_and_return(
    hass, takeover, freezer
):
    entry, writes, wire, extended = takeover
    original_config = copy.deepcopy(dict(entry.data))
    before = {entity: hass.states.get(entity) for entity in DEVICES}
    assert len(attributes(hass, entry)) == 5
    assert entry.runtime_data.native is None
    assert all(
        value["shadow_state"] == "waiting"
        for entity, value in attributes(hass, entry).items()
        if entity in DEVICES[:3]
    )

    # Real reports confirm a non-recovering cold room. Margin needs a full stable
    # observation window; a plain half-degree step only needs two reports.
    for _ in range(10 if extended else 1):
        await observe(hass, entry, freezer)
        if attributes(hass, entry)[DEVICES[0]]["shadow_state"] == "proposed":
            break
    shadow = attributes(hass, entry)
    target = 24.5 if extended else 22.5
    assert shadow[DEVICES[0]]["shadow_setpoint_c"] == target
    assert shadow[DEVICES[0]]["shadow_step_c"] == 0.5
    assert all(hass.states.get(entity) is before[entity] for entity in DEVICES)
    assert writes == []
    payload = next(payload for path, payload in reversed(wire) if path == "control")
    assert len(payload["units"]) == 5
    assert payload["units"][0]["samples"] == payload["units"][1]["samples"]
    assert all(unit["step_c"] == 0.5 for unit in payload["units"])
    assert all(unit["blocked"] for unit in payload["units"][3:])
    if extended:
        assert "setpoint_margin_c" not in payload["units"][0]
        assert "setpoint_margin_c" not in payload["units"][1]

    old_shadow = entry.runtime_data
    await reconfigure(hass, entry, native=True)
    assert entry.runtime_data is not old_shadow
    assert entry.runtime_data.native is not None
    assert writes == [], "Configuration/setup must not issue actuator commands"
    assert [unit["temperature"] for unit in entry.data["units"]] == list(SOURCES)
    if extended:
        assert entry.data["units"][0]["setpoint_margin_c"] == 1
    for _ in range(12 if extended else 1):
        await observe(hass, entry, freezer)
        if writes:
            break
    assert len(writes) == 1, "Exactly one device may be adjusted in a plant cycle"
    assert writes[0][:2] == (
        "set_temperature",
        {"entity_id": DEVICES[0], "temperature": target},
    )
    assert all(hass.states.get(entity) is before[entity] for entity in DEVICES[1:])
    assert all(hass.states.get(entity).state == "off" for entity in DEVICES[3:])
    controller = entry.runtime_data.native
    assert controller.data["pending"] is None
    assert controller.data["readback"][DEVICES[0]]["result"] == "confirmed"
    assert controller.data["readback"][DEVICES[0]]["observed_c"] == target
    assert not controller.data["paused"]
    deadline = controller.data["next_at"]
    assert dt_util.parse_datetime(deadline) > dt_util.utcnow()
    assert await controller.store.async_load() == controller.data

    # Entry unload/setup is a real persistence restart, not an in-memory reset.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not controller.running
    restarted = entry.runtime_data.native
    assert restarted is not controller
    assert restarted.data["next_at"] == deadline
    assert len(writes) == 1
    await observe(hass, entry, freezer, seconds=60)
    assert dt_util.utcnow() < dt_util.parse_datetime(deadline)
    assert len(writes) == 1
    waiting = next(payload for path, payload in reversed(wire) if path == "control")
    assert all(unit["blocked"] for unit in waiting["units"])

    saved = copy.deepcopy(await restarted.store.async_load())
    await reconfigure(hass, entry, native=False)
    assert entry.runtime_data.native is None
    assert not restarted.running
    for _ in range(10 if extended else 1):
        await observe(hass, entry, freezer)
        if attributes(hass, entry)[DEVICES[0]]["shadow_state"] == "proposed":
            break
    assert attributes(hass, entry)[DEVICES[0]]["shadow_state"] == "proposed"
    assert len(writes) == 1, "Returning to shadow must never execute its proposal"
    assert await restarted.store.async_load() == saved
    assert entry.data["units"] == original_config["units"]


async def test_rejected_takeover_remains_shadow_without_any_device_write(
    hass, takeover, freezer
):
    entry, writes, _, _ = takeover
    await observe(hass, entry, freezer)
    assert attributes(hass, entry)[DEVICES[0]]["shadow_state"] == "proposed"
    await reconfigure(hass, entry, native=True, confirm=False)
    assert entry.data["shadow_control"] is True
    assert entry.data["native_control"] is False
    assert entry.runtime_data.native is None
    assert writes == []


@pytest.mark.parametrize("native", [False, True])
async def test_shared_sensor_loss_blocks_both_associated_devices(
    hass, takeover, freezer, native
):
    entry, writes, wire, _ = takeover
    if native:
        await reconfigure(hass, entry, native=True)
    await observe(hass, entry, freezer)
    if native:
        # Clear the test's successful step before measuring the sensor-loss phase.
        assert len(writes) == 1
    count = len(writes)
    hass.states.async_set(SOURCES[0], "unavailable", SENSOR_ATTRS)
    await refresh(hass, entry)
    states = attributes(hass, entry)
    for entity in DEVICES[:2]:
        assert states[entity]["room_c"] is None
        if not native:
            assert states[entity]["shadow_state"] == "blocked"
            assert states[entity]["shadow_setpoint_c"] is None
    payload = next(payload for path, payload in reversed(wire) if path == "control")
    assert payload["units"][0]["blocked"] and payload["units"][1]["blocked"]
    assert payload["units"][0]["samples"] == payload["units"][1]["samples"] == []
    assert len(writes) == count


@pytest.mark.parametrize("native", [False, True])
async def test_conflicting_head_blocks_complete_plant(hass, takeover, freezer, native):
    entry, writes, wire, _ = takeover
    if native:
        await reconfigure(hass, entry, native=True)
    # A formerly off head entering cooling conflicts with the heating plant.
    hass.states.async_set(DEVICES[4], "cool", DEVICE_ATTRS)
    await observe(hass, entry, freezer)
    assert writes == []
    payload = next(payload for path, payload in reversed(wire) if path == "control")
    assert all(unit["blocked"] for unit in payload["units"])
    if not native:
        assert all(
            value["shadow_state"] == "blocked"
            for value in attributes(hass, entry).values()
        )


@pytest.mark.parametrize("takeover", ["no-readback"], indirect=True)
async def test_unconfirmed_step_pauses_across_restart_and_resume_keeps_cooldown(
    hass, takeover, freezer
):
    entry, writes, _, _ = takeover
    await reconfigure(hass, entry, native=True)
    await observe(hass, entry, freezer)
    assert len(writes) == 1
    assert entry.runtime_data.native.data["pending"] is not None
    await observe(hass, entry, freezer, seconds=91)
    state = attributes(hass, entry)[DEVICES[0]]
    assert state["last_readback"]["result"] == "timeout"
    assert state["automation_state"] == "paused"
    until = state["pause_until"]
    assert until
    deadline = entry.runtime_data.native.data["next_at"]
    assert len(writes) == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await refresh(hass, entry)
    state = attributes(hass, entry)[DEVICES[0]]
    assert state["automation_state"] == "paused"
    assert state["pause_until"] == until
    sensor = next(
        sensor for sensor in hass.data["climatiq"] if sensor.climate == DEVICES[0]
    )
    await hass.services.async_call(
        "climatiq",
        "resume",
        {
            "entity_id": sensor.entity_id,
            "pause_until": until,
        },
        blocking=True,
    )
    assert entry.runtime_data.native.data["next_at"] == deadline
    await observe(hass, entry, freezer, seconds=60)
    assert dt_util.utcnow() < dt_util.parse_datetime(deadline)
    assert len(writes) == 1
