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
    hass.states.async_set(CLIMATE, options.get("initial_mode", "off"), attrs)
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
    for key in ("adaptive_range", "mpc_control", "fan_start_hour", "fan_end_hour"):
        if key in options:
            data[key] = options[key]
    if options.get("selection"):
        data["automatic_selection"] = [CLIMATE]
    if options.get("measured_selection"):
        data.update(
            power_sensor="sensor.selection_power",
            outdoor_temperature="sensor.selection_outdoor",
        )
        for room in (ROOM, "sensor.other_heat_room"):
            hass.states.async_set(room, "22.9", ROOM_ATTRS)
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
            return {
                "service": "climatiq",
                "api": 1,
                "full_range": True,
                "report_interval": True,
            }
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
    ("evidence", "starts"),
    [
        (((600.2, 20), (300.1, 20), (0, 20)), True),
        (((640, 20), (320, 20), (0, 20)), True),
        (((720, 20), (360, 20), (0, 20)), True),
        (((1200, 20), (600, 20), (0, 20)), True),
        # Without a learned cadence a missed report looks like a slower sensor.
        (((900, 20), (600, 20), (0, 20)), False),
        (((1800, 20), (1200, 20), (0, 20)), False),
    ],
)
async def test_heat_start_follows_the_sensor_report_cadence(
    hass, heat_plant, evidence, starts
):
    """Continuity is relative to the sensor's own cadence, not a fixed 300 s."""
    entry, writes, _, responses, _ = heat_plant
    seed_cold(entry, evidence)
    await refresh(hass, entry)
    assert (writes == [temperature_write()]) is starts
    assert (responses[-1]["command"] == expected_command()) is starts


@pytest.mark.parametrize(
    ("period", "evidence", "starts"),
    [
        # One missing report (2 T, with jitter) is forgiven ...
        (300.1, ((900, 20), (600, 20), (0, 20)), True),
        (300.1, ((950, 20), (650, 20), (0, 20)), True),
        (600, ((1800, 20), (1200, 20), (0, 20)), True),
        # ... two in a row (3 T) are not.
        (300.1, ((1200, 20), (900, 20), (0, 20)), False),
        (600, ((2400, 20), (1800, 20), (0, 20)), False),
    ],
)
async def test_heat_start_forgives_one_missed_report(
    hass, heat_plant, period, evidence, starts
):
    from custom_components.climatiq.quality import QualityTracker

    entry, writes, _, responses, _ = heat_plant
    entry.runtime_data.trackers.setdefault(("room", CLIMATE), QualityTracker()).seed(
        ROOM, period, "fixed"
    )
    seed_cold(entry, evidence)
    await refresh(hass, entry)
    assert (writes == [temperature_write()]) is starts
    assert (responses[-1]["command"] == expected_command()) is starts


async def report_every(hass, entry, freezer, period, reports, value="20"):
    """Real reports at the sensor cadence with coordinator polls in between."""
    for index in range(reports):
        if index:
            freezer.tick(timedelta(seconds=period - 31))
            await refresh(hass, entry)  # a poll just before the next report
            freezer.tick(timedelta(seconds=31))
        hass.states.async_set(ROOM, value, ROOM_ATTRS)
        await hass.async_block_till_done()
        await refresh(hass, entry)


@pytest.mark.parametrize("period", [300.1, 360, 600])
async def test_live_reports_at_any_cadence_start_heating(
    hass, heat_plant, freezer, period
):
    entry, writes, requests, _, _ = heat_plant
    entry.runtime_data.samples[CLIMATE].clear()
    await report_every(hass, entry, freezer, period, 2)
    assert writes == []  # one interval is not yet a persistent deviation
    freezer.tick(timedelta(seconds=period))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes == [temperature_write()]
    unit = requests[-1]["units"][0]
    assert unit["report_interval_s"] == pytest.approx(period)


@pytest.mark.parametrize("period", [300.1, 600])
async def test_silent_sensor_raises_repair_after_three_missed_reports(
    hass, heat_plant, freezer, period
):
    from homeassistant.helpers import issue_registry as ir

    entry, *_ = heat_plant
    issue = f"room_sensor_{entry.entry_id}_1"
    await report_every(hass, entry, freezer, period, 8)  # classified as fixed
    quality = entry.runtime_data.room_quality[CLIMATE]
    assert quality["typical_interval_s"] == pytest.approx(period)
    freezer.tick(timedelta(seconds=2 * period))
    await refresh(hass, entry)
    assert ir.async_get(hass).async_get_issue("climatiq", issue) is None
    freezer.tick(timedelta(seconds=period + 1))
    await refresh(hass, entry)
    assert ir.async_get(hass).async_get_issue("climatiq", issue) is not None
    assert entry.runtime_data.room_quality[CLIMATE]["silent"] is True
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert ir.async_get(hass).async_get_issue("climatiq", issue) is None


async def test_recorder_seeds_cadence_after_restart(hass, heat_plant):
    from types import SimpleNamespace

    entry, _, requests, _, _ = heat_plant
    now = dt_util.utcnow()
    rows = [
        SimpleNamespace(last_updated=now - timedelta(seconds=600 * k), state="20")
        for k in (40, 38, 37, 34, 33, 30, 29, 27, 26, 25, 20, 19)
    ]
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={ROOM: rows},
        ),
    ):
        await entry.runtime_data.seed_cadence()
    entry.runtime_data.samples[CLIMATE].clear()
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["typical_interval_s"] == 600
    assert requests[-1]["units"][0]["report_interval_s"] == 600
    assert entry.runtime_data.room_quality[CLIMATE]["pattern"] == "fixed"


async def test_recorder_seed_ignores_restart_rows(hass, heat_plant):
    """unavailable/unknown and the restored value never define the cadence."""
    from types import SimpleNamespace

    entry, _, requests, _, _ = heat_plant
    now = dt_util.utcnow()
    ages = [600 * k for k in (40, 38, 37, 34, 33, 30, 29, 27, 26, 25, 20, 19)]
    rows = [(age, "20") for age in ages]
    for start in (45 * 600, 15 * 600 + 77, 10 * 600 + 13):
        rows += [(start, "unavailable"), (start - 1.5, "unknown"), (start - 54, "20")]
    rows = [
        SimpleNamespace(last_updated=now - timedelta(seconds=age), state=state)
        for age, state in sorted(rows, reverse=True)
    ]
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={ROOM: rows},
        ),
    ):
        await entry.runtime_data.seed_cadence()
    entry.runtime_data.samples[CLIMATE].clear()
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["typical_interval_s"] == 600
    assert requests[-1]["units"][0]["report_interval_s"] == 600
    assert entry.runtime_data.room_quality[CLIMATE]["pattern"] == "fixed"


async def test_recorder_seeds_an_on_change_pattern(hass, heat_plant):
    """After a restart a rare on_change sensor is not reported as silent."""
    from types import SimpleNamespace

    entry, *_ = heat_plant
    now = dt_util.utcnow()
    stamps = []
    for ramp in range(4):
        start = 4 * 3600 * (ramp + 1) + 17 * ramp  # quiet spans are arbitrary
        stamps += [start - 30 * k for k in range(5)]
    rows = [
        SimpleNamespace(last_updated=now - timedelta(seconds=t), state="20")
        for t in sorted(stamps, reverse=True)
    ]
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={ROOM: rows},
        ),
    ):
        await entry.runtime_data.seed_cadence()
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["pattern"] == "on_change"


# Irregular, but each gap is within 1.5 typical intervals.
ON_CHANGE_GAPS = (40, 100, 40, 100, 40, 100)


async def on_change_history(hass, entry, freezer, values, before=None):
    """A thermometer reporting only when its 0.1 K reading changes."""
    entry.runtime_data.samples[CLIMATE].clear()
    # The room was quiet for 45 min before: plausible silence may last 1.5x.
    freezer.tick(timedelta(seconds=100))
    hass.states.async_set(ROOM, before or values[-1], ROOM_ATTRS)
    await refresh(hass, entry)
    freezer.tick(timedelta(seconds=2700))
    hass.states.async_set(ROOM, values[0], ROOM_ATTRS)
    await refresh(hass, entry)
    for gap, value in zip(ON_CHANGE_GAPS, values[1:], strict=True):
        freezer.tick(timedelta(seconds=gap))
        hass.states.async_set(ROOM, value, ROOM_ATTRS)
        await hass.async_block_till_done()
        await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["pattern"] == "on_change"


@pytest.mark.parametrize("heat_plant", [{"permission": []}], indirect=True)
async def test_plausible_silence_does_not_block_a_heat_start(hass, heat_plant, freezer):
    entry, writes, requests, _, _ = heat_plant
    cold = ("21.1", "21.0", "21.1", "21.0", "20.9", "21.0", "20.9")
    await on_change_history(hass, entry, freezer, cold)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": [CLIMATE]}
    )
    freezer.tick(timedelta(hours=1))
    await refresh(hass, entry)
    quality = entry.runtime_data.room_quality[CLIMATE]
    assert (quality["silence"], quality["status"]) == ("plausible", "stable")
    unit = requests[-1]["units"][0]
    assert unit["silence"] == "plausible" and unit["samples"][-1] == [0, 20.9]
    assert writes == [temperature_write()]
    assert not [
        i
        for i in __import__("homeassistant.helpers.issue_registry", fromlist=["x"])
        .async_get(hass)
        .issues.values()
        if i.translation_key == "room_sensor_not_reporting"
    ]


@pytest.mark.parametrize("heat_plant", [{"permission": []}], indirect=True)
async def test_plausible_silence_ends_with_repair_and_no_heat_start(
    hass, heat_plant, freezer
):
    """Past the cap a dead on_change sensor degrades: repair, no stale value."""
    from homeassistant.helpers import issue_registry as ir

    entry, writes, requests, _, _ = heat_plant
    issue = f"room_sensor_{entry.entry_id}_1"
    cold = ("21.1", "21.0", "21.1", "21.0", "20.9", "21.0", "20.9")
    await on_change_history(hass, entry, freezer, cold)
    freezer.tick(timedelta(hours=1))
    await refresh(hass, entry)
    quality = entry.runtime_data.room_quality[CLIMATE]
    assert quality["silence"] == "plausible"
    cap = quality["quiet_max_s"]
    assert ir.async_get(hass).async_get_issue("climatiq", issue) is None
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": [CLIMATE]}
    )
    freezer.tick(timedelta(seconds=cap - 3600 + 1))
    await refresh(hass, entry)
    quality = entry.runtime_data.room_quality[CLIMATE]
    assert (quality["silence"], quality["reason"]) == ("suspicious", "silence_too_long")
    assert ir.async_get(hass).async_get_issue("climatiq", issue) is not None
    assert not entry.runtime_data.samples[CLIMATE]
    unit = requests[-1]["units"][0]
    assert unit["samples"] == [] and "last_known" not in unit
    assert "silence" not in unit
    assert CLIMATE not in entry.runtime_data.native.last_known
    assert writes == []


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "initial_mode": "heat",
            "attrs": {"temperature": 20, "min_temp": 18, "current_temperature": 22},
            "fan_start_hour": 8,
            "fan_end_hour": 20,
        }
    ],
    indirect=True,
)
# Many splits report hvac_action "heating" for the whole Heat mode.
@pytest.mark.parametrize("action", [{}, {"hvac_action": "heating"}])
async def test_plausible_silence_does_not_block_an_overheat_stop(
    hass, heat_plant, freezer, action
):
    entry, writes, _, _, override = heat_plant
    override["command"] = None
    start = dt_util.as_local(dt_util.utcnow()).replace(hour=10, minute=0)
    if start < dt_util.as_local(dt_util.utcnow()) + timedelta(hours=1):
        start += timedelta(days=1)
    freezer.move_to(start)
    hass.states.async_set(
        CLIMATE,
        "heat",
        {
            **ATTRS,
            "temperature": 20,
            "min_temp": 18,
            "current_temperature": 22,
            **action,
        },
    )
    hot = ("24.5", "24.6", "24.5", "24.6", "24.5", "24.6", "24.5")
    await on_change_history(hass, entry, freezer, hot, before="22.5")
    off = ("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})
    # Opt in now: the settled-target timer starts with this fresh report.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_selection": [CLIMATE]}
    )
    await refresh(hass, entry)
    assert off not in writes
    freezer.tick(timedelta(hours=1))
    await refresh(hass, entry)
    assert entry.runtime_data.room_quality[CLIMATE]["silence"] == "plausible"
    assert off in writes


async def test_recorder_seed_is_scheduled_at_setup(hass, enable_custom_integrations):
    from custom_components.climatiq.coordinator import ClimatIQCoordinator

    hass.states.async_set(CLIMATE, "off", ATTRS)
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    entry = MockConfigEntry(
        domain="climatiq",
        title="Seed",
        data={
            "name": "Seed",
            "url": "http://backend.invalid",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "units": [
                {"climate": CLIMATE, "temperature": ROOM, "min_c": 21.5, "max_c": 23}
            ],
        },
    )
    entry.add_to_hass(hass)

    async def backend(hass, url, path, payload=None, *, headers=None):
        return {"comfort": ["within"], "defrost_per_hour": None}

    with (
        patch.object(api, "_request", side_effect=backend),
        patch.object(hass.config, "components", hass.config.components | {"recorder"}),
        patch.object(ClimatIQCoordinator, "seed_cadence") as seed,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    seed.assert_called_once()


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
    from custom_components.climatiq.ha_host import HomeAssistantHost
    from custom_components.climatiq.native import _permit_starts

    first = {"climate": CLIMATE, "temperature": ROOM}
    second = {"climate": OTHER, "temperature": ROOM}
    profiles = [{"mode": "off"}, {"mode": "heat"}]
    _permit_starts(
        HomeAssistantHost(hass, None),
        {"units": [first, second], "automatic_heat": [CLIMATE]},
        profiles,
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


@pytest.mark.parametrize(
    "heat_plant",
    [{"selection": True, "initial_mode": "heat", "attrs": {"fan_mode": "low"}}],
    indirect=True,
)
@pytest.mark.parametrize(
    "changed",
    [
        {"temperature": 21},
        {"fan_mode": "high"},
        {"fan_mode": None},
        {"fan_mode": "auto"},
        {"mode": "heat"},
    ],
)
async def test_selected_stop_requires_exact_echo(hass, heat_plant, changed, freezer):
    from homeassistant.helpers import issue_registry as ir

    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", return_value=offer):
        await refresh(hass, entry)
    assert writes == [("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})]
    assert not controller.data.get("auto_stopped")
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "fan_mode": "low"})
    await hass.async_block_till_done()
    assert CLIMATE in controller.data["auto_stopped"]
    assert controller.prepared is None
    freezer.tick(timedelta(minutes=4))
    mode = changed.get("mode", "off")
    hass.states.async_set(
        CLIMATE,
        mode,
        {
            **ATTRS,
            "fan_mode": "low",
            **{k: v for k, v in changed.items() if k != "mode"},
        },
    )
    await hass.async_block_till_done()
    if "fan_mode" in changed:
        assert CLIMATE in controller.data["auto_stopped"]
        assert not controller.data.get("held")
        assert not controller.data["paused"]
        return
    assert CLIMATE not in controller.data["auto_stopped"]
    if mode == "heat":
        assert controller.data["paused"][CLIMATE]
        assert not controller.data.get("held")
        return
    assert controller.data["held"][CLIMATE]
    assert controller.data["selection_attention"][CLIMATE] == "changed_while_stopped"
    assert ir.async_get(hass).async_get_issue(
        "climatiq", f"device_selection_{entry.entry_id}"
    )


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "initial_mode": "heat"}], indirect=True
)
async def test_selected_stop_revalidated_after_save(hass, heat_plant):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", side_effect=[offer, None]):
        await refresh(hass, entry)
    assert not writes
    assert controller.data["pending"] is None
    assert controller.data["next_at"] is None


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "initial_mode": "heat"}], indirect=True
)
async def test_pending_selected_stop_remains_owned_after_reload(
    hass, heat_plant, freezer
):
    entry, writes, _, _, override = heat_plant
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(
        entry.runtime_data.native.selection, "choose", return_value=offer
    ):
        await refresh(hass, entry)
    assert len(writes) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_set(CLIMATE, "off", ATTRS)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    controller = entry.runtime_data.native
    assert controller.data["auto_stopped"][CLIMATE]
    assert not controller.data.get("held")
    assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_stop"
    assert controller.prepared is None
    assert len(writes) == 1
    await restart_cold_room(hass, entry, freezer, writes, ATTRS)


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "selection": True,
            "fan_start_hour": 0,
            "fan_end_hour": 24,
            "initial_mode": "heat",
            "attrs": {"min_temp": 20},
        }
    ],
    indirect=True,
)
async def test_selected_restart_prepares_then_switches(hass, heat_plant, freezer):
    entry, writes, _, responses, _ = heat_plant
    controller = entry.runtime_data.native
    freezer.tick(timedelta(minutes=31))
    await set_feedback_room(hass, entry, "23.3")
    freezer.tick(timedelta(minutes=3))
    await set_feedback_room(hass, entry, "23.4")
    assert not writes
    freezer.tick(timedelta(minutes=3))
    await set_feedback_room(hass, entry, "23.5")
    assert writes == [("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})]
    hass.states.async_set(CLIMATE, "off", ATTRS)
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=16))
    await set_feedback_room(hass, entry, "21.9")
    freezer.tick(timedelta(minutes=3))
    await set_feedback_room(hass, entry, "21.8")
    freezer.tick(timedelta(minutes=3))
    await set_feedback_room(hass, entry, "21.7")
    assert writes[1:] == [temperature_write()]
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert CLIMATE in controller.data["auto_stopped"]
    await refresh(hass, entry)
    assert writes[2:] == [mode_write()]
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert CLIMATE not in controller.data["auto_stopped"]
    assert all(r["command"] is None for r in responses)


@pytest.mark.parametrize(
    ("heat_plant", "veto"),
    [
        ({"initial_mode": "heat", "attrs": {"min_temp": 20}}, "disabled"),
        (
            {"initial_mode": "heat", "attrs": {"min_temp": 20}, "selection": True},
            "peak",
        ),
        (
            {"initial_mode": "heat", "attrs": {"min_temp": 20}, "selection": True},
            "manual",
        ),
        (
            {"initial_mode": "heat", "attrs": {"min_temp": 20}, "selection": True},
            "quality",
        ),
        (
            {
                "initial_mode": "heat",
                "attrs": {"min_temp": 20},
                "selection": True,
                "other_mode": "off",
            },
            "cold_peer",
        ),
    ],
    indirect=["heat_plant"],
)
async def test_selection_stop_veto(hass, heat_plant, freezer, veto):
    entry, writes, *_ = heat_plant
    freezer.tick(timedelta(minutes=31))
    if veto == "manual":
        hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 20.5})
        await hass.async_block_till_done()
    for i in range(3):
        if i:
            freezer.tick(timedelta(minutes=3))
        if veto == "cold_peer":
            hass.states.async_set("sensor.other_heat_room", "20.5", ROOM_ATTRS)
        attrs = (
            {**ROOM_ATTRS, "assumed_state": True} if veto == "quality" else ROOM_ATTRS
        )
        temp = "22.8" if veto == "peak" and i < 2 else str(23.3 + i / 10)
        hass.states.async_set(ROOM, temp, attrs)
        await refresh(hass, entry)
    assert writes == []


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "selection": True,
            "measured_selection": True,
            "initial_mode": "heat",
            "other_mode": "heat",
            "attrs": {"temperature": 21.5},
            "unit": {"max_c": 24},
            "permission": [],
        }
    ],
    indirect=True,
)
async def test_selected_trial_learns_paired_combinations_from_live_meter(
    hass, heat_plant, freezer
):
    entry, writes, _, _, _ = heat_plant
    controller = entry.runtime_data.native
    selection = controller.selection
    power = "sensor.selection_power"
    outdoor = "sensor.selection_outdoor"
    other_room = "sensor.other_heat_room"

    def building_rooms():
        return entry.runtime_data.habitat.state["homes"]

    async def sample(watts=None, room_c=22.9):
        freezer.tick(timedelta(seconds=30))
        hass.states.async_set(ROOM, f"{room_c:.4f}", ROOM_ATTRS)
        hass.states.async_set(other_room, "22.9", ROOM_ATTRS)
        hass.states.async_set(outdoor, "9.2", ROOM_ATTRS)
        if watts is not None:
            hass.states.async_set(
                power, str(watts), {"device_class": "power", "unit_of_measurement": "W"}
            )
        await refresh(hass, entry)

    for _ in range(63):
        await sample(600)
    key = selection.key
    baseline = selection.history.lookup(
        controller.data["selection"], dt_util.utcnow().timestamp(), key, 2
    )
    assert baseline[3].minutes == 30
    assert baseline[3].watts == pytest.approx(600)
    assert writes == []
    assert entry.data["automatic_heat"] == []
    assert building_rooms()[ROOM]["passive"] == 0
    assert building_rooms()[other_room]["passive"] == 0

    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "automatic_heat": [CLIMATE]}
    )
    # Keep the next refresh outside the meter freshness window.
    for _ in range(3):
        freezer.tick(timedelta(seconds=30))
    # Rooms reporting every 30 s missed reports meanwhile: a fresh trend
    # needs five contiguous minutes again, while the meter stays stale.
    for _ in range(10):
        await sample()
        assert writes == []
        assert selection.key is None

    await sample(600)
    assert selection.diagnostics[CLIMATE] == "thermal_trial"
    expected_stop = ("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})
    assert writes == [expected_stop]
    assert CLIMATE not in controller.data.get("auto_stopped", {})
    assert hass.states.get(CLIMATE).state == "heat"
    assert building_rooms()[ROOM]["passive"] == 0
    loss_before_stop = building_rooms()[ROOM]["loss"]

    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 21.5})
    await hass.async_block_till_done()
    assert CLIMATE in controller.data["auto_stopped"]
    assert hass.states.get(OTHER).state == "heat"
    for index in range(61):
        await sample(360, room_c=22.9 - index * 0.1 / 60)
    assert selection.key == key
    paired = selection.history.lookup(
        controller.data["selection"], dt_util.utcnow().timestamp(), key, 2
    )
    assert paired[2].minutes == paired[3].minutes == 30
    assert paired[2].watts == pytest.approx(360)
    assert paired[3].watts == pytest.approx(600)
    assert paired[2].rates == pytest.approx((-0.2, 0), abs=0.005)
    assert building_rooms()[ROOM]["passive"] > 0
    assert building_rooms()[ROOM]["loss"] < loss_before_stop
    assert hass.states.get(OTHER).state == "heat"
    assert building_rooms()[other_room]["passive"] == 0

    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22})
    await hass.async_block_till_done()
    assert CLIMATE not in controller.data["auto_stopped"]
    assert controller.data["held"][CLIMATE]
    assert writes == [expected_stop]


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "selection": True,
            "fan_start_hour": 0,
            "fan_end_hour": 24,
            "initial_mode": "heat",
            "attrs": {"temperature": 21.5},
            "unit": {"setpoint_reduction_c": 0.5},
        }
    ],
    indirect=True,
)
async def test_device_reduction_before_stop_preserves_room_band(
    hass, heat_plant, freezer
):
    entry, writes, requests, *_ = heat_plant
    freezer.tick(timedelta(minutes=31))
    await set_feedback_room(hass, entry, "23.5")
    freezer.tick(timedelta(minutes=1))
    await set_feedback_room(hass, entry, "23.5")
    assert writes == [temperature_write(21)]
    assert requests[-1]["units"][0]["min_c"] == 21.5
    hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 21})
    await hass.async_block_till_done()
    for _ in range(14):
        freezer.tick(timedelta(minutes=1))
        await set_feedback_room(hass, entry, "23.5")
    assert len(writes) == 1
    freezer.tick(timedelta(minutes=2))
    await set_feedback_room(hass, entry, "23.5")
    assert writes[1:] == [temperature_write(20.5)]


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "initial_mode": "heat",
            "attrs": {"temperature": 23},
            "unit": {"setpoint_reduction_c": 1.5},
        }
    ],
    indirect=True,
)
async def test_stored_reduction_does_not_limit_raise(hass, heat_plant, freezer):
    entry, writes, requests, *_ = heat_plant
    for _ in range(20):
        freezer.tick(timedelta(minutes=1))
        await set_feedback_room(hass, entry, "20")
    assert writes == [temperature_write(23.5)]
    assert "setpoint_margin_c" not in requests[-1]["units"][0]


@pytest.mark.parametrize(
    "heat_plant",
    [{"selection": True, "initial_mode": "heat", "attrs": {"fan_mode": "low"}}],
    indirect=True,
)
@pytest.mark.parametrize(
    "feedback",
    ["gap_reload", "no_target", "target_changed", "fan_changed", "restart_reload"],
)
async def test_selected_stop_partial_feedback(hass, heat_plant, freezer, feedback):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", return_value=offer):
        await refresh(hass, entry)
    attrs = {**ATTRS, "temperature": None}
    hass.states.async_set(CLIMATE, "off", attrs)
    await hass.async_block_till_done()
    assert controller.data["pending"]
    if feedback == "no_target":
        freezer.tick(timedelta(minutes=2))
        await refresh(hass, entry)
    else:
        attrs["temperature"] = 21 if feedback == "target_changed" else 20
        if feedback == "fan_changed":
            attrs["fan_mode"] = "high"
        hass.states.async_set(CLIMATE, "off", attrs)
        await hass.async_block_till_done()
    if feedback in ("no_target", "fan_changed", "target_changed"):
        assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_stop"
        assert controller.data["auto_stopped"][CLIMATE]
        assert not controller.data.get("held")
        if feedback == "no_target":
            attrs["temperature"] = 20
            hass.states.async_set(CLIMATE, "off", attrs)
            await hass.async_block_till_done()
        await restart_cold_room(hass, entry, freezer, writes, attrs)
        return
    assert controller.data["auto_stopped"][CLIMATE]
    if feedback == "restart_reload":
        freezer.tick(timedelta(minutes=16))
        hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
        with patch.object(
            controller.selection, "choose", return_value=expected_command()
        ):
            await refresh(hass, entry)
        assert writes[-1] == temperature_write()
    hass.states.async_set(CLIMATE, "unavailable", {})
    await hass.async_block_till_done()
    assert controller.data["auto_stopped"][CLIMATE]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    controller = entry.runtime_data.native
    hass.states.async_set(CLIMATE, "off", attrs)
    await hass.async_block_till_done()
    if feedback == "restart_reload":
        assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_restart"
    assert controller.data["auto_stopped"][CLIMATE]
    assert not controller.data.get("held")
    await restart_cold_room(hass, entry, freezer, writes, attrs)


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "initial_mode": "heat",
            "selection": True,
            "attrs": {"temperature": 22.5},
            "measured_selection": True,
            "mpc_control": True,
            "unit": {"max_c": 24},
        }
    ],
    indirect=True,
)
async def test_last_head_thermal_trial_at_normal_target_with_mpc(
    hass, heat_plant, freezer
):
    entry, writes, *_ = heat_plant
    controller = entry.runtime_data.native
    for _ in range(61):
        freezer.tick(timedelta(seconds=30))
        hass.states.async_set(ROOM, "22.9", ROOM_ATTRS)
        hass.states.async_set("sensor.selection_outdoor", "8", ROOM_ATTRS)
        hass.states.async_set(
            "sensor.selection_power",
            "450",
            {"device_class": "power", "unit_of_measurement": "W"},
        )
        await refresh(hass, entry)
    assert controller.mpc.loaded
    assert writes == [("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})]
    assert controller.selection.diagnostics[CLIMATE] == "thermal_trial"
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    assert controller.data["readback"][CLIMATE]["reason"] == "thermal_trial"


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "selection": True,
            "fan_start_hour": 0,
            "fan_end_hour": 24,
            "initial_mode": "heat",
            "attrs": {"temperature": 21.5},
            "adaptive_range": True,
            "unit": {"setpoint_reduction_c": 1},
        }
    ],
    indirect=True,
)
async def test_adaptive_range_does_not_block_reduction(hass, heat_plant, freezer):
    entry, writes, *_ = heat_plant
    freezer.tick(timedelta(minutes=31))
    for _ in range(8):
        freezer.tick(timedelta(minutes=3))
        await set_feedback_room(hass, entry, "23.5")
    assert writes == [temperature_write(21)]


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "initial_mode": "heat",
            "selection": True,
            "other_mode": "off",
            "attrs": {"temperature": 22.5},
        }
    ],
    indirect=True,
)
async def test_stale_independent_peer_does_not_veto_owned_recovery(
    hass, heat_plant, freezer
):
    entry, writes, *_ = heat_plant
    controller = entry.runtime_data.native
    # Isolate recovery from the initial warm-stop decision.
    offer = {"index": 0, "from_c": 22.5, "to_c": 22.5, "hvac_mode": "off"}
    with patch.object(controller.selection, "choose", return_value=offer):
        await set_feedback_room(hass, entry, "22.2")
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "temperature": 22.5})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=16))
    for temp in ("21.9", "21.8", "21.7"):
        freezer.tick(timedelta(minutes=3))
        await set_feedback_room(hass, entry, temp)
    assert writes[-1] == mode_write()


async def restart_cold_room(hass, entry, freezer, writes, attrs):
    controller = entry.runtime_data.native
    previous = len(writes)
    freezer.tick(timedelta(minutes=16))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    seed_cold(entry)
    await refresh(hass, entry)
    assert writes[previous:] == [temperature_write()]
    hass.states.async_set(CLIMATE, "off", {**attrs, "temperature": 22.5})
    await hass.async_block_till_done()
    await refresh(hass, entry)
    assert writes[previous:] == [temperature_write(), mode_write()]
    hass.states.async_set(CLIMATE, "heat", {**attrs, "temperature": 22.5})
    await hass.async_block_till_done()
    assert CLIMATE not in controller.data["auto_stopped"]


@pytest.mark.parametrize("heat_plant", [{"selection": True}], indirect=True)
@pytest.mark.parametrize("rate", [0.05, 0.1, 0.3, 3.5])
@pytest.mark.parametrize("conventional", [True, False])
async def test_owned_recovery_horizon(hass, heat_plant, freezer, rate, conventional):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    controller.data["auto_stopped"] = {CLIMATE: dt_util.utcnow().isoformat()}
    freezer.tick(timedelta(minutes=18))
    hass.states.async_set(ROOM, "20", ROOM_ATTRS)
    seed_cold(entry, [(age, 20 - rate * age / 3600) for age in (360, 180, 0)])
    override["command"] = expected_command() if conventional else None
    await refresh(hass, entry)
    assert writes == ([temperature_write()] if rate < 3 else [])


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "selection": True,
            "initial_mode": "heat",
            "attrs": {"temperature": 22.5, "min_temp": 22.5},
            "fan_start_hour": 8,
            "fan_end_hour": 20,
        }
    ],
    indirect=True,
)
@pytest.mark.parametrize("quiet_check", [True, False])
async def test_overheat_night_cycles(hass, heat_plant, freezer, quiet_check):
    entry, writes, _, _, override = heat_plant
    override["command"] = None
    start = dt_util.as_local(dt_util.utcnow()).replace(hour=21, minute=0)
    if start < dt_util.as_local(dt_util.utcnow()) + timedelta(hours=1):
        start += timedelta(days=1)
    freezer.move_to(start)

    async def hot(value, stop):
        before = len(writes)
        hass.states.async_set(ROOM, str(value), ROOM_ATTRS)
        seed_cold(entry, [(age, value) for age in (360, 180, 0)])
        await refresh(hass, entry)
        if not stop:
            assert len(writes) == before
            return
        assert writes[before:] == [
            ("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})
        ]
        attrs = {**ATTRS, "temperature": 22.5, "min_temp": 22.5}
        hass.states.async_set(CLIMATE, "off", attrs)
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=16))
        hass.states.async_set(ROOM, "20", ROOM_ATTRS)
        seed_cold(entry)
        await refresh(hass, entry)
        assert writes[-1] == mode_write()
        hass.states.async_set(CLIMATE, "heat", attrs)
        await hass.async_block_till_done()

    if quiet_check:
        await hot(23.8, False)
        await hot(24.0, False)
        return
    await hot(24.2, True)
    freezer.tick(timedelta(minutes=35))
    await hot(24.2, False)
    freezer.tick(timedelta(minutes=85))
    await hot(24.2, True)
    freezer.tick(timedelta(hours=2, minutes=5))
    await hot(24.2, False)
    freezer.tick(timedelta(hours=2))
    await hot(24.2, True)
    freezer.tick(timedelta(hours=4, minutes=5))
    await hot(24.2, False)
    freezer.tick(timedelta(hours=21))
    await hot(24.2, True)
    freezer.tick(timedelta(hours=2, minutes=5))
    await hot(24.2, True)


@pytest.mark.parametrize(
    "heat_plant",
    [
        {
            "selection": True,
            "initial_mode": "heat",
            "attrs": {"temperature": 20, "min_temp": 18, "current_temperature": 22},
            "fan_start_hour": 8,
            "fan_end_hour": 20,
        }
    ],
    indirect=True,
)
@pytest.mark.parametrize(
    ("target", "head", "stop"),
    [
        (20, 22, True),  # live case: head forbids lowering, room keeps hot
        (20, 20.5, True),  # target far below the band, head irrelevant
        (22, 20.5, True),  # boundary: exactly 1 K below the band maximum
        (22.5, 20.5, False),  # near the maximum lowering is still preferred
        (22.5, 23.5, True),  # control refuses to lower above upper - 1
    ],
)
# A five-minute thermometer reports slightly after 300 s, never exactly on it.
@pytest.mark.parametrize(
    "ages", [(360, 180, 0), (600.2, 300.1, 0), (720, 360, 0), (1200, 600, 0)]
)
async def test_overheat_stops_when_lowering_does_not_help(
    hass, heat_plant, freezer, target, head, stop, ages
):
    """Stop once a settled target leaves the room hot or cannot be lowered."""
    entry, writes, _, _, override = heat_plant
    override["command"] = None
    start = dt_util.as_local(dt_util.utcnow()).replace(hour=10, minute=0)
    if start < dt_util.as_local(dt_util.utcnow()) + timedelta(hours=1):
        start += timedelta(days=1)
    freezer.move_to(start)
    attrs = {
        **ATTRS,
        "temperature": target,
        "min_temp": 18,
        "current_temperature": head,
    }
    hass.states.async_set(CLIMATE, "heat", attrs)
    off = ("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})

    async def hot():
        hass.states.async_set(ROOM, "24.2", ROOM_ATTRS)
        seed_cold(entry, [(age, 24.2) for age in ages])
        await refresh(hass, entry)

    if target != ATTRS["temperature"]:
        # A differing target counts as a manual change; let that pause expire.
        await hot()
        freezer.tick(timedelta(minutes=31))
    # A freshly seen target first gets time to act.
    await hot()
    assert off not in writes
    freezer.tick(timedelta(minutes=31))
    await hot()
    assert (off in writes) is stop


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "initial_mode": "heat"}], indirect=True
)
async def test_stop_timeout_while_unavailable(hass, heat_plant, freezer):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", return_value=offer):
        await refresh(hass, entry)
    hass.states.async_set(CLIMATE, "unavailable", {})
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=95))
    await refresh(hass, entry)
    hass.states.async_set(CLIMATE, "off", ATTRS)
    await hass.async_block_till_done()
    assert controller.data["auto_stopped"][CLIMATE]
    assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_stop"
    assert not controller.data.get("held")
    await restart_cold_room(hass, entry, freezer, writes, ATTRS)


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "other_mode": "heat"}], indirect=True
)
async def test_cold_owned_restart_precedes_peer_correction(hass, heat_plant, freezer):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    controller.data["auto_stopped"] = {CLIMATE: dt_util.utcnow().isoformat()}

    async def demand(seconds, peer_target):
        freezer.tick(timedelta(seconds=seconds))
        hass.states.async_set(ROOM, "20", ROOM_ATTRS)
        hass.states.async_set("sensor.other_heat_room", "21", ROOM_ATTRS)
        seed_cold(entry)
        entry.runtime_data.samples[OTHER].clear()
        entry.runtime_data.samples[OTHER].extend(
            (at, 21) for at, _ in entry.runtime_data.samples[CLIMATE]
        )
        override["command"] = {
            "index": 1,
            "from_c": peer_target,
            "to_c": peer_target + 0.5,
        }
        await refresh(hass, entry)

    await demand(960, 20)
    assert writes == [temperature_write()]
    # The first restart gets no echo. At the next slot, let the peer act.
    freezer.tick(timedelta(seconds=95))
    await refresh(hass, entry)
    assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_restart"
    await demand(805, 20)
    assert writes[-1] == ("set_temperature", {"entity_id": OTHER, "temperature": 20.5})
    assert CLIMATE in controller.data["auto_stopped"]
    hass.states.async_set(OTHER, "heat", {**ATTRS, "temperature": 20.5})
    await hass.async_block_till_done()
    await demand(900, 20.5)
    assert writes[2:] == [temperature_write()]


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "initial_mode": "heat"}], indirect=True
)
async def test_off_fan_settles_before_manual_handover(hass, heat_plant, freezer):
    entry, _, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", return_value=offer):
        await refresh(hass, entry)
    hass.states.async_set(CLIMATE, "off", ATTRS)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=12))
    hass.states.async_set(CLIMATE, "off", {**ATTRS, "fan_mode": "auto"})
    await hass.async_block_till_done()
    assert controller.data["auto_stopped"][CLIMATE]
    assert not controller.data.get("held")
    freezer.tick(timedelta(seconds=95))
    hass.states.async_set(
        CLIMATE, "off", {**ATTRS, "fan_mode": "auto", "temperature": 21}
    )
    await hass.async_block_till_done()
    assert CLIMATE not in controller.data["auto_stopped"]
    assert controller.data["held"][CLIMATE]


@pytest.mark.parametrize("heat_plant", [{"initial_mode": "heat"}], indirect=True)
@pytest.mark.parametrize("flag", ["restored", "assumed_state"])
async def test_manual_off_resume_while_unverified(hass, heat_plant, flag):
    entry, writes, *_ = heat_plant
    controller = entry.runtime_data.native
    hass.states.async_set(CLIMATE, "off", ATTRS)
    await hass.async_block_till_done()
    token = controller.data["paused"][CLIMATE]
    assert controller.data["held"][CLIMATE]
    hass.states.async_set(CLIMATE, "off", {**ATTRS, flag: True})
    await refresh(hass, entry)
    assert controller.status(CLIMATE) == ("paused", token)
    await controller.resume(CLIMATE, token)
    await refresh(hass, entry)
    assert controller.status(CLIMATE) == ("blocked", None)
    assert entry.runtime_data.data[0]["automation_reason"] == "unverified_device"
    assert not writes


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "initial_mode": "heat"}], indirect=True
)
@pytest.mark.parametrize("delay", [110, 300, None])
async def test_stop_timeout_while_still_heating(hass, heat_plant, freezer, delay):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", return_value=offer):
        await refresh(hass, entry)
    freezer.tick(timedelta(seconds=91))
    await refresh(hass, entry)
    assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_stop"
    assert CLIMATE in controller.data["auto_stopped"]
    assert not controller.data.get("held")
    assert not controller.data["paused"]
    freezer.tick(timedelta(seconds=10))
    await refresh(hass, entry)
    if delay is None:
        freezer.tick(timedelta(minutes=16))
        await set_feedback_room(hass, entry, "22")
        assert CLIMATE not in controller.data["auto_stopped"]
        assert controller.status(CLIMATE) == ("active", None)
        assert len(writes) == 1
        return
    freezer.tick(timedelta(seconds=delay - 101))
    hass.states.async_set(CLIMATE, "off", ATTRS)
    await hass.async_block_till_done()
    assert CLIMATE in controller.data["auto_stopped"]
    assert not controller.data.get("held")
    await restart_cold_room(hass, entry, freezer, writes, ATTRS)


@pytest.mark.parametrize(
    "heat_plant",
    [
        {"selection": True, "initial_mode": "heat", "attrs": {"min_temp": 20}},
        {
            "selection": True,
            "initial_mode": "heat",
            "attrs": {"min_temp": 20},
            "fan_start_hour": 0,
            "fan_end_hour": 24,
        },
    ],
    indirect=True,
)
async def test_default_and_all_day_stop_hours(hass, heat_plant, freezer):
    entry, writes, *_ = heat_plant
    start = dt_util.as_local(dt_util.utcnow()).replace(hour=23, minute=0) + timedelta(
        days=1
    )
    freezer.move_to(start)
    hass.states.async_set(ROOM, "23.2", ROOM_ATTRS)
    seed_cold(entry, [(age, 23.2) for age in (360, 180, 0)])
    await refresh(hass, entry)
    if entry.data.get("fan_end_hour") == 24:
        assert writes == [("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})]
    else:
        assert writes == []


@pytest.mark.parametrize(
    "heat_plant", [{"selection": True, "initial_mode": "heat"}], indirect=True
)
@pytest.mark.parametrize("minutes", [4, 5, 6])
@pytest.mark.parametrize("poll_at_timeout", [True, False])
async def test_off_after_stop_deadline(
    hass, heat_plant, freezer, minutes, poll_at_timeout
):
    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    offer = {"index": 0, "from_c": 20, "to_c": 20, "hvac_mode": "off"}
    override["command"] = None
    with patch.object(controller.selection, "choose", return_value=offer):
        await refresh(hass, entry)
    freezer.tick(timedelta(seconds=90))
    if poll_at_timeout:
        await refresh(hass, entry)
    freezer.tick(timedelta(minutes=minutes))
    hass.states.async_set(CLIMATE, "off", ATTRS)
    await hass.async_block_till_done()
    if minutes <= 5:
        assert CLIMATE in controller.data["auto_stopped"]
        assert not controller.data.get("held")
    else:
        assert CLIMATE not in controller.data.get("auto_stopped", {})
        assert controller.data["held"][CLIMATE]
        assert controller.status(CLIMATE)[0] == "paused"
    assert len(writes) == 1


@pytest.mark.parametrize(
    "heat_plant",
    [{"selection": True, "initial_mode": "heat", "attrs": {"min_temp": 20}}],
    indirect=True,
)
@pytest.mark.parametrize("fan_after", [None, 30, 120])
async def test_ignored_overheat_stops_back_off_and_retry(
    hass, heat_plant, freezer, fan_after
):
    from homeassistant.helpers import issue_registry as ir

    entry, writes, _, _, override = heat_plant
    controller = entry.runtime_data.native
    override["command"] = None

    async def hot_after(seconds):
        freezer.tick(timedelta(seconds=seconds))
        hass.states.async_set(ROOM, "24.6", ROOM_ATTRS)
        seed_cold(entry, [(age, 24.6) for age in (360, 180, 0)])
        await refresh(hass, entry)

    await hot_after(1900)
    stop = ("set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"})
    assert writes == [stop]
    for count, hours in enumerate((2, 4, 8, 8), start=1):
        if fan_after is None:
            await hot_after(91)
            await hot_after(809)
            assert controller.status(CLIMATE) == ("active", None)
            assert controller.data["selection_attention"][CLIMATE] == "unconfirmed_stop"
            assert ir.async_get(hass).async_get_issue(
                "climatiq", f"device_selection_{entry.entry_id}"
            )
        else:
            # Alternate fan settings while still heating, before or after timeout.
            if fan_after > 90:
                await hot_after(91)
            freezer.tick(timedelta(seconds=fan_after - (91 if fan_after > 90 else 0)))
            fan = "high" if count % 2 else "low"
            hass.states.async_set(
                CLIMATE, "heat", {**ATTRS, "min_temp": 20, "fan_mode": fan}
            )
            await hass.async_block_till_done()
            assert controller.status(CLIMATE)[0] == "paused"
        assert CLIMATE not in controller.data.get("auto_stopped", {})
        await hot_after(2700)
        assert writes == [stop] * count
        assert controller.status(CLIMATE) == ("active", None)
        await hot_after(hours * 3600 - 3600)
        assert writes == [stop] * count
        await hot_after(900)
        assert writes == [stop] * (count + 1)
