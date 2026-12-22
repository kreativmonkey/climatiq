"""Shadow-control contract through HA setup, coordinator and sensor output."""

import asyncio
import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from app.control import control
from custom_components.climatiq import api

CLIMATE = "climate.shadow_test"
ROOM = "sensor.shadow_room"
OTHER = "climate.shadow_other"
OTHER_ROOM = "sensor.shadow_other_room"
ATTRS = {
    "temperature": 22,
    "current_temperature": 19,
    "min_temp": 16,
    "max_temp": 30,
    "target_temp_step": 0.5,
    "supported_features": 1,
    "fan_mode": "low",
}


@pytest.fixture
async def shadow_plant(hass, enable_custom_integrations, request):
    options = getattr(request, "param", {})
    writes, requests = [], []

    async def record(call):
        writes.append((call.service, dict(call.data)))

    for service in (
        "set_temperature",
        "set_hvac_mode",
        "set_fan_mode",
        "turn_on",
        "turn_off",
    ):
        hass.services.async_register("climate", service, record)
    hass.states.async_set(CLIMATE, "heat", ATTRS)
    hass.states.async_set(ROOM, "19", {"unit_of_measurement": "°C"})
    hass.states.async_set(OTHER, "off", ATTRS)
    hass.states.async_set(OTHER_ROOM, "22", {"unit_of_measurement": "°C"})
    unit = {"climate": CLIMATE, "temperature": ROOM, "min_c": 20, "max_c": 24}
    if "step_override_c" in options:
        unit["step_override_c"] = options["step_override_c"]
    if "margin" in options:
        unit.update(min_c=21.5, max_c=22.5, setpoint_margin_c=options["margin"])
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    entry = MockConfigEntry(
        domain="climatiq",
        title="Shadow test",
        data={
            "name": "Shadow test",
            "url": "http://backend",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "enable_preview": False,
            "shadow_control": True,
            **options.get("permissions", {}),
            "native_control": options.get("native_control", False),
            "units": [
                unit,
                {"climate": OTHER, "temperature": OTHER_ROOM, "min_c": 20, "max_c": 24},
            ],
        },
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        if path == "health":
            return {
                "service": "climatiq",
                "api": 1,
                "setpoint_margin": options.get("supported", True),
            }
        if path == "assess":
            return {"comfort": ["below", "within"], "defrost_per_hour": None}
        assert path == "control"
        requests.append(copy.deepcopy(payload))
        return control(payload)

    # Shadow must not even construct the native persistence adapter.
    with (
        patch.object(api, "_request", side_effect=backend),
        patch("custom_components.climatiq.native.controller_store") as store,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, writes, requests, store
        assert writes == []
        store.assert_not_called()
        assert entry.runtime_data.native is None


async def refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def seed(entry, temperature=19):
    now = dt_util.utcnow()
    samples = entry.runtime_data.samples[CLIMATE]
    samples.clear()
    samples.extend(
        [
            (now - timedelta(seconds=120), temperature),
            (now - timedelta(seconds=60), temperature),
        ]
    )


def output(hass, entry):
    sensor = next(
        sensor
        for sensor in hass.data["climatiq"]
        if sensor.coordinator.config_entry is entry and sensor.climate == CLIMATE
    )
    state = hass.states.get(sensor.entity_id)
    assert state is not None
    attrs = state.attributes
    assert attrs["shadow_control"] is True
    assert attrs["shadow_state"] in {
        "proposed",
        "blocked",
        "hold",
        "waiting",
        "unavailable",
    }
    assert "shadow_setpoint_c" in attrs
    assert "shadow_step_c" in attrs
    return attrs


@pytest.mark.parametrize(
    "shadow_plant,step",
    [({}, 0.5), ({"step_override_c": 1.0}, 1.0)],
    indirect=["shadow_plant"],
)
async def test_proposal_is_stateless_every_cycle(hass, shadow_plant, step):
    entry, writes, requests, store = shadow_plant
    before = hass.states.get(CLIMATE)
    seed(entry)
    count = len(requests)
    for _ in range(3):
        await refresh(hass, entry)
        attrs = output(hass, entry)
        assert attrs["shadow_state"] == "proposed"
        assert attrs["shadow_step_c"] == step
        assert attrs["shadow_setpoint_c"] == 22 + step
        assert requests[-1]["units"][0]["step_c"] == step
        assert requests[-1]["units"][0]["blocked"] is False
        assert hass.states.get(CLIMATE) is before
    assert len(requests) == count + 3
    assert len({item["request_id"] for item in requests[-3:]}) == 3
    assert writes == []
    store.assert_not_called()


@pytest.mark.parametrize("mode", ["cool", "dry", "unavailable"])
async def test_other_unit_mode_conflict_blocks_whole_system(hass, shadow_plant, mode):
    entry, _, _, _ = shadow_plant
    seed(entry)
    hass.states.async_set(OTHER, mode, ATTRS)
    await refresh(hass, entry)
    attrs = output(hass, entry)
    assert attrs["shadow_state"] == "blocked"
    assert attrs["shadow_setpoint_c"] is None


@pytest.mark.parametrize("shadow_plant", [{"native_control": True}], indirect=True)
async def test_shadow_takes_precedence_over_native_flag(hass, shadow_plant):
    entry, writes, _, store = shadow_plant
    before = {
        entity: hass.states.get(entity) for entity in (CLIMATE, ROOM, OTHER, OTHER_ROOM)
    }
    seed(entry)
    await refresh(hass, entry)
    assert output(hass, entry)["shadow_state"] == "proposed"
    assert all(hass.states.get(entity) is state for entity, state in before.items())
    assert entry.runtime_data.native is None
    assert writes == []
    store.assert_not_called()


async def test_another_active_controller_does_not_block_hypothetical_proposal(
    hass, shadow_plant
):
    entry, _, _, _ = shadow_plant
    hass.states.async_set(
        "sensor.other_controller",
        "versuch",
        {"managed_climates": {"room": CLIMATE}, "managed_heads": ["shadow_test"]},
    )
    seed(entry)
    await refresh(hass, entry)
    assert output(hass, entry)["shadow_state"] == "proposed"


async def test_waiting_without_history_then_hold_inside_comfort_band(
    hass, shadow_plant
):
    entry, _, _, _ = shadow_plant
    assert output(hass, entry)["shadow_state"] == "waiting"
    hass.states.async_set(ROOM, "22", {"unit_of_measurement": "°C"})
    seed(entry, temperature=22)
    await refresh(hass, entry)
    attrs = output(hass, entry)
    assert attrs["shadow_state"] == "hold"
    assert attrs["shadow_setpoint_c"] is None


async def test_missing_sensor_clears_previous_proposal(hass, shadow_plant):
    entry, _, _, _ = shadow_plant
    seed(entry)
    await refresh(hass, entry)
    assert output(hass, entry)["shadow_state"] == "proposed"
    hass.states.async_remove(ROOM)
    await refresh(hass, entry)
    attrs = output(hass, entry)
    assert attrs["shadow_state"] in {"blocked", "unavailable"}
    assert attrs["shadow_setpoint_c"] is None


@pytest.mark.parametrize("failure", ["transport", "request_id", "malformed"])
async def test_broken_response_clears_previous_proposal(hass, shadow_plant, failure):
    entry, _, _, _ = shadow_plant
    seed(entry)
    await refresh(hass, entry)
    assert output(hass, entry)["shadow_state"] == "proposed"
    original = api._request

    async def broken(hass, url, path, payload=None, *, headers=None):
        if path != "control":
            return await original(hass, url, path, payload)
        if failure == "transport":
            raise api.BackendError
        return {
            "request_id": "0" * 32
            if failure == "request_id"
            else payload["request_id"],
            "command": {"index": 0, "from_c": 22, "to_c": 22.5}
            if failure == "request_id"
            else [],
        }

    with patch.object(api, "_request", side_effect=broken):
        await refresh(hass, entry)
    attrs = output(hass, entry)
    assert attrs["shadow_state"] == "unavailable"
    assert attrs["shadow_setpoint_c"] is None


@pytest.mark.parametrize("changed", [CLIMATE, ROOM])
async def test_inflight_data_race_discards_stale_proposal(hass, shadow_plant, changed):
    entry, writes, _, _ = shadow_plant
    seed(entry)
    entered, release = asyncio.Event(), asyncio.Event()
    original = api._request

    async def delayed(hass, url, path, payload=None, *, headers=None):
        response = await original(hass, url, path, payload)
        if path == "control":
            entered.set()
            await release.wait()
        return response

    with patch.object(api, "_request", side_effect=delayed):
        task = asyncio.create_task(entry.runtime_data.async_refresh())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if changed == CLIMATE:
                hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
            else:
                hass.states.async_set(ROOM, "23", {"unit_of_measurement": "°C"})
            changed_state = hass.states.get(changed)
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
        await hass.async_block_till_done()
    attrs = output(hass, entry)
    assert attrs["shadow_state"] in {"blocked", "unavailable"}
    assert attrs["shadow_setpoint_c"] is None
    assert hass.states.get(changed) is changed_state
    assert writes == []


@pytest.mark.parametrize(
    "shadow_plant, expected",
    [
        ({"margin": 1}, 23.5),
        ({"margin": 1.5, "step_override_c": 1}, 24),
        ({"margin": 0.5}, None),
        ({"margin": 2, "supported": False}, None),
    ],
    indirect=["shadow_plant"],
)
async def test_ac22_observed_setpoint_needs_stability_and_backend_support(
    hass, shadow_plant, freezer, expected
):
    entry, writes, requests, _ = shadow_plant
    for minutes in range(0, 17, 2):
        if minutes:
            freezer.tick(timedelta(minutes=2))
        hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        attrs = output(hass, entry)
        assert (attrs["min_c"], attrs["max_c"]) == (21.5, 22.5)
        assert "setpoint_margin_c" not in requests[-1]["units"][1]
        if minutes < 15:
            assert attrs["shadow_setpoint_c"] is None
            assert "setpoint_margin_c" not in requests[-1]["units"][0]
    assert attrs["shadow_setpoint_c"] == expected
    if expected:
        assert attrs["setpoint_margin_status"] == "ready"
        assert (
            requests[-1]["units"][0]["setpoint_margin_c"]
            == attrs["configured_setpoint_margin_c"]
        )
    else:
        assert attrs["setpoint_margin_status"] in (
            "unsupported_backend",
            "limit_reached",
        )
    # Change and reversal between polls invalidate the entire stable period.
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 24})
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert "setpoint_margin_c" not in requests[-1]["units"][0]
    assert output(hass, entry)["shadow_setpoint_c"] is None
    assert not writes


@pytest.mark.parametrize("shadow_plant", [{"margin": 2}], indirect=True)
async def test_ac22_reset_after_lost_temperature(hass, shadow_plant, freezer):
    entry, _, requests, _ = shadow_plant
    for _ in range(5):
        freezer.tick(timedelta(minutes=4))
        hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
    assert output(hass, entry)["shadow_setpoint_c"] == 23.5
    hass.states.async_set(ROOM, "unavailable")
    hass.states.async_set(ROOM, "21.2", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert output(hass, entry)["setpoint_margin_status"] == "stabilizing"
    assert "setpoint_margin_c" not in requests[-1]["units"][0]


@pytest.mark.parametrize(
    "shadow_plant",
    [
        {"native_control": native, "permissions": {"automatic_heat": [CLIMATE]}}
        for native in (False, True)
    ],
    indirect=True,
)
async def test_shadow_cold_start_ignores_stale_permissions(hass, shadow_plant):
    entry, _, requests, _ = shadow_plant
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "hvac_modes": ["heat", "off"]})
    now = dt_util.utcnow()
    samples = entry.runtime_data.samples[CLIMATE]
    samples.clear()
    samples.extend((now - timedelta(seconds=age), 19) for age in (367, 183, 63))
    await refresh(hass, entry)
    attrs = output(hass, entry)
    assert attrs["shadow_state"] == "blocked"
    assert "shadow_hvac_mode" not in attrs
    assert not requests[-1]["units"][0].get("allow_heat_start")
    assert entry.data["automatic_heat"] == []
