"""One learned freshness judgement for the AC power meter, used by every path.

The meter may report only on change: a steady compressor leaves it silent for
hours. Silence is judged from the meter's learned pattern and the plant's own
operating state, never from a fixed age.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq import cadence
from custom_components.climatiq.quality import PlantChange, QualityTracker

from integration_tests.test_fan_native import (
    CLIMATE,
    GATE,
    ROOM,
    ROOM_ATTRS,
    fan_plant as fan_plant,
    refresh,
)

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
METER = "sensor.mpc_meter"
OUTDOOR = "sensor.mpc_outdoor"
WATTS = {"device_class": "power", "unit_of_measurement": "W"}
PLANT = {
    "config": {
        "mpc_control": True,
        "outdoor_temperature": OUTDOOR,
        "power_sensor": METER,
    },
    "attrs": {"fan_mode": "40%", "hvac_action": "heating"},
}


def at(seconds):
    return START + timedelta(seconds=seconds)


def meter(seconds, value="507", changed=None):
    return SimpleNamespace(
        entity_id=METER,
        state=value,
        last_reported=at(seconds),
        last_changed=at(seconds if changed is None else changed),
        attributes={"unit_of_measurement": "W"},
    )


def device(seconds, mode="heat", action="heating", setpoint=24):
    return SimpleNamespace(
        entity_id=CLIMATE,
        state=mode,
        last_updated=at(seconds),
        attributes={"hvac_action": action, "temperature": setpoint},
    )


def ramps(quiet_spans):
    """Recorder rows of an on-change meter: short ramps, then long silences."""
    stamps, t = [], 0.0
    for span in quiet_spans:
        for _ in range(5):
            stamps.append(t)
            t += 20
        t += span
    stamps.append(t)
    return stamps


# Irregular quiet spans (not locked to the 20 s ramp grid): on_change.
SEEN = (3611, 2707, 10793, 5419, 1903)
SHORT = (2011, 2707, 3013, 1903)


def seeded(spans=SEEN):
    interval, pattern, longest = cadence.recorder_profile(ramps(spans))
    assert pattern == "on_change"
    tracker = QualityTracker()
    tracker.seed(METER, interval, pattern, longest)
    return tracker


def judge(tracker, plant, state, now, devices=None):
    devices = [device(0)] if devices is None else devices
    context = plant.observe(devices, state, at(now), tracker.typical())
    return tracker.observe(state, at(now), learned=True, **context)


def test_silent_on_change_meter_stays_plausible_while_the_plant_is_unchanged():
    tracker, plant = seeded(), PlantChange()
    judge(tracker, plant, meter(0), 0)
    result = judge(tracker, plant, meter(0), 40 * 60)
    assert (result["status"], result["reason"]) == ("stable", "stable_context")
    assert result["pattern"] == "on_change"
    assert result["weight"] == 1


def test_silence_beyond_the_learned_quiet_max_is_stale():
    tracker, plant = seeded(SHORT), PlantChange()
    judge(tracker, plant, meter(0), 0)
    cap = judge(tracker, plant, meter(0), 60)["quiet_max_s"]
    assert cap == pytest.approx(1.5 * (3013 + 20))  # last ramp report to next
    assert judge(tracker, plant, meter(0), cap - 30)["status"] == "stable"
    late = judge(tracker, plant, meter(0), cap + 30)
    assert (late["status"], late["reason"]) == ("stale", "silence_too_long")


def test_operating_change_without_meter_answer_is_suspicious():
    tracker, plant = seeded(), PlantChange()
    judge(tracker, plant, meter(0), 0)
    judge(tracker, plant, meter(0), 3600)
    # The unit reports it stopped heating; the meter never answers.
    idle = [device(3600 + 60, action="idle")]
    waiting = judge(tracker, plant, meter(0), 3600 + 90, idle)
    assert waiting["status"] == "stable"  # still within the reaction window
    late = judge(tracker, plant, meter(0), 3600 + 60 + plant.window_s + 30, idle)
    assert (late["status"], late["reason"]) == ("stale", "change_expected")
    # A meter report answers the change; the value is valid again.
    answer = meter(3600 + 60 + plant.window_s + 40, "12")
    back = judge(tracker, plant, answer, 3600 + 60 + plant.window_s + 45, idle)
    assert back["status"] in ("fresh", "stable")


def test_setpoint_and_fan_changes_are_no_evidence_against_the_meter():
    """Inside a dead band a setpoint move leaves power unchanged; the
    on-change meter then rightly stays silent."""
    tracker, plant = seeded(), PlantChange()
    judge(tracker, plant, meter(0), 0)
    moved = [device(600, setpoint=22.5)]
    moved[0].attributes["fan_mode"] = "60%"
    result = judge(tracker, plant, meter(0), 40 * 60, moved)
    assert (result["status"], result["reason"]) == ("stable", "stable_context")


def test_a_report_just_before_the_observed_change_answers_it():
    """A polled climate entity may show the change after the meter did."""
    tracker, plant = seeded(), PlantChange()
    judge(tracker, plant, meter(0), 0)
    judge(tracker, plant, meter(3000, "15"), 3000)
    idle = [device(3000 + 120, action="idle")]
    result = judge(tracker, plant, meter(3000, "15"), 3000 + 50 * 60, idle)
    assert result["status"] == "stable"


def test_reaction_window_is_learned_from_answered_changes():
    tracker, plant = seeded(), PlantChange()
    t, action = 0, "heating"
    judge(tracker, plant, meter(t), t)
    assert plant.window_s == cadence.MAX_INTERVAL_S  # bootstrap
    for _ in range(4):
        t += 3600
        action = "idle" if action == "heating" else "heating"
        judge(tracker, plant, meter(t - 3600), t, [device(t, action=action)])
        # The meter answers each operating change within 40 s.
        judge(tracker, plant, meter(t + 40, str(t)), t + 45, [device(t, action=action)])
    assert plant.window_s == pytest.approx(
        max(cadence.GAP * 40, cadence.fresh_s(tracker.typical()))
    )
    assert plant.window_s < cadence.MAX_INTERVAL_S


def test_heartbeat_meter_missing_beats_is_stale():
    tracker, plant = QualityTracker(), PlantChange()
    reports = [
        (0, "0"),
        (600, "0"),
        (1200, "0"),
        (1240, "350"),
        (1303, "507"),
        (1903, "507"),
        (2503, "507"),
        (3103, "507"),
        (3141, "12"),
        (3741, "12"),
    ]
    for seconds, value in reports:
        state = meter(seconds, value)
        result = judge(tracker, plant, state, seconds)
    assert result["pattern"] == "on_change"
    assert result["heartbeat_s"] == pytest.approx(600)
    one = judge(tracker, plant, meter(3741, "12"), 3741 + 2 * 600 + 30)
    assert one["status"] in ("fresh", "stable")
    missed = judge(tracker, plant, meter(3741, "12"), 3741 + 2.5 * 600 + 30)
    assert (missed["status"], missed["reason"]) == ("stale", "heartbeat_missed")


def test_live_long_silences_outlast_report_bursts():
    """Ramps fill the 32-interval history quickly; the longest quiet spans seen
    must still bound plausible silence."""
    tracker, plant = QualityTracker(), PlantChange()
    t, value = 0, 0
    for span in (7000, 6000, 7500, 6500, 7200, 6800):
        for _ in range(10):  # a burst of 10 reports, 20 s apart
            value += 1
            judge(tracker, plant, meter(t, str(value)), t)
            t += 20
        judge(tracker, plant, meter(t - 20, str(value)), t - 20 + span - 1)
        t += span
    result = judge(tracker, plant, meter(t - span, str(value)), t)
    assert result["quiet_max_s"] == pytest.approx(1.5 * 7500, abs=40)


# --- Coordinator: every control path uses the same judgement -----------------


async def seed_meter(hass, entry, spans=SEEN):
    now = dt_util.utcnow()
    stamps = ramps(spans)
    rows = [
        SimpleNamespace(
            last_updated=now - timedelta(seconds=stamps[-1] - stamp + 60),
            state=str(300 + index % 7),
        )
        for index, stamp in enumerate(stamps)
    ]
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={METER: rows},
        ),
    ):
        await entry.runtime_data.seed_cadence()


async def silent_meter(hass, entry, freezer, minutes, before=None):
    """The meter reports 507 W once, then stays silent; everything else reports."""
    hass.states.async_set(OUTDOOR, "10", ROOM_ATTRS)
    hass.states.async_set(METER, "507", WATTS)
    await refresh(hass, entry)
    elapsed = 0
    while elapsed < minutes * 60:
        freezer.tick(timedelta(seconds=240))
        elapsed += 240
        if before is not None:
            before(elapsed)
        hass.states.async_set(ROOM, "22.1", ROOM_ATTRS)
        hass.states.async_set(OUTDOOR, "10", ROOM_ATTRS)
        state = hass.states.get(CLIMATE)
        hass.states.async_set(CLIMATE, state.state, dict(state.attributes))
        hass.states.async_set(GATE, "on")
        await hass.async_block_till_done()
        await refresh(hass, entry)


def outcome(hass, entry):
    coordinator = entry.runtime_data
    native = coordinator.native
    return (
        coordinator.input_quality[METER],
        native.mpc.diagnostics,
        native.mpc.meter,
        native.fan.watts,
        coordinator.data[0].get("power_quality"),
    )


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_silent_on_change_meter_keeps_mpc_and_fan_supplied(
    hass, fan_plant, freezer
):
    entry, *_ = fan_plant
    await seed_meter(hass, entry)
    await silent_meter(hass, entry, freezer, 40)
    quality, decision, meter_frame, fan_watts, shown = outcome(hass, entry)
    assert (quality["status"], quality["reason"]) == ("stable", "stable_context")
    assert decision.get("input_issue") != "power"
    assert meter_frame["power_w"] == 507
    assert meter_frame["power_fresh"] is True
    assert fan_watts == 507
    assert shown["status"] == "stable" and shown["reason"] == "stable_context"


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_operating_change_without_meter_answer_drops_power(
    hass, fan_plant, freezer
):
    entry, *_ = fan_plant

    def stop(elapsed):
        if elapsed == 45 * 60 - 60:
            state = hass.states.get(CLIMATE)
            hass.states.async_set(
                CLIMATE, state.state, {**state.attributes, "hvac_action": "idle"}
            )

    await seed_meter(hass, entry)
    await silent_meter(hass, entry, freezer, 92, stop)
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert (quality["status"], quality["reason"]) == ("stale", "change_expected")
    assert decision["input_issue"] == "power"
    assert meter_frame["power_fresh"] is False
    assert fan_watts is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_silence_beyond_quiet_max_drops_power(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    await seed_meter(hass, entry, SHORT)
    await silent_meter(hass, entry, freezer, 80)  # quiet max: 1.5 x 3013 s
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert (quality["status"], quality["reason"]) == ("stale", "silence_too_long")
    assert decision["input_issue"] == "power"
    assert meter_frame["power_fresh"] is False
    assert fan_watts is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
@pytest.mark.parametrize(
    ("state", "attrs"),
    [("unavailable", WATTS), ("unknown", WATTS), ("507", {**WATTS, "restored": True})],
)
async def test_unavailable_or_restored_meter_is_never_used(
    hass, fan_plant, freezer, state, attrs
):
    entry, *_ = fan_plant
    await seed_meter(hass, entry)
    await silent_meter(hass, entry, freezer, 4)
    hass.states.async_set(METER, state, attrs)
    await hass.async_block_till_done()
    await refresh(hass, entry)
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert quality["status"] == "missing" and quality["weight"] == 0
    assert decision.get("input_issue") in ("power", None)  # None: native priority
    assert meter_frame["power_w"] is None and meter_frame["power_fresh"] is False
    assert fan_watts is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_fresh_report_works_as_before(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    await silent_meter(hass, entry, freezer, 4)
    hass.states.async_set(METER, "370", WATTS)
    await hass.async_block_till_done()
    await refresh(hass, entry)
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert quality["status"] == "fresh"
    assert decision.get("input_issue") != "power"
    assert meter_frame["power_w"] == 370 and meter_frame["power_fresh"] is True
    assert fan_watts == 370
