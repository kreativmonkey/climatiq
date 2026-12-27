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


def device(
    seconds,
    mode="heat",
    action="heating",
    setpoint=24,
    reported=None,
    entity=CLIMATE,
    **attrs,
):
    return SimpleNamespace(
        entity_id=entity,
        state=mode,
        last_updated=at(seconds),
        last_reported=at(seconds if reported is None else reported),
        attributes={"hvac_action": action, "temperature": setpoint, **attrs},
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
    devices = [device(now)] if devices is None else devices
    context = plant.observe(devices, state, at(now), tracker.typical())
    return tracker.observe(state, at(now), learned=True, **context)


# A steady compressor: small, irregular report-to-report jitter.
JITTER = ((-980, "507"), (-943, "501"), (-853, "507"), (-808, "503"), (-658, "507"))
JITTER += ((-598, "501"), (-388, "507"), (-348, "501"), (-290, "505"), (-212, "501"))


def started(spans=SEEN, value="507"):
    """A seeded meter after its startup value, some jitter, and a real report
    of `value` at 30 s."""
    tracker, plant = seeded(spans), PlantChange()
    tracker.expect_restore()  # set up while HA starts
    judge(tracker, plant, meter(-1000, "501"), -1000)
    for seconds, jitter in JITTER:
        judge(tracker, plant, meter(seconds, jitter), seconds)
    first = judge(tracker, plant, meter(30, value), 30)
    assert first["startup_value"] is False
    return tracker, plant


def stop_answered(tracker, plant, t, answer=40, unit=CLIMATE):
    """The unit stops at t; the meter answers with a real step after
    `answer` seconds; the unit starts 600 s later, answered as well. The
    meter's last report (507 W) before t is at t - 3600 or earlier."""
    last = plant._reports[-1]
    held = meter(last[0] - START.timestamp(), f"{last[1]:g}")
    judge(tracker, plant, held, t - 30, [device(t - 30, entity=unit)])
    idle = [device(t, action="idle", entity=unit)]
    judge(tracker, plant, held, t, idle)
    judge(tracker, plant, meter(t + answer, "12"), t + answer + 5, idle)
    start = t + 600
    devices = [device(start, entity=unit)]
    judge(tracker, plant, meter(t + answer, "12"), start, devices)
    judge(tracker, plant, meter(start + answer, "507"), start + answer + 5, devices)
    return start + answer


def taught(answers=3):
    """The meter has reliably answered `answers` stops and starts."""
    tracker, plant = started()
    t = 600
    for _ in range(answers):
        t = stop_answered(tracker, plant, t + 1200)
    return tracker, plant, t


def unanswered_stop(tracker, plant, state, t, reply=None):
    """The unit stops at t; the meter stays silent or only jitters."""
    judge(tracker, plant, state, t - 30, [device(t - 30)])
    idle = [device(t, action="idle")]
    if reply is not None:
        state = meter(t + 40, reply)
        judge(tracker, plant, state, t + 45, idle)
    return state, idle


def test_silent_on_change_meter_stays_plausible_while_the_plant_is_unchanged():
    tracker, plant = started()
    result = judge(tracker, plant, meter(30), 40 * 60)
    assert (result["status"], result["reason"]) == ("stable", "stable_context")
    assert result["pattern"] == "on_change"
    assert result["weight"] == 1
    assert plant.pending is False


def test_silence_beyond_the_learned_quiet_max_is_stale():
    tracker, plant = started(SHORT)
    cap = judge(tracker, plant, meter(30), 60)["quiet_max_s"]
    assert cap == pytest.approx(1.5 * (3013 + 20))  # last ramp report to next
    assert judge(tracker, plant, meter(30), 30 + cap - 30)["status"] == "stable"
    late = judge(tracker, plant, meter(30), 30 + cap + 30)
    assert (late["status"], late["reason"]) == ("stale", "silence_too_long")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # heat -> off while the compressor already idles
        (("heat", "idle"), ("off", "off")),
        # off -> heat with the room above setpoint: the compressor stays idle
        (("off", "off"), ("heat", "idle")),
        # A setpoint or fan move inside the dead band
        (("heat", "heating"), ("heat", "heating")),
    ],
)
def test_only_compressor_activity_flips_need_a_meter_answer(before, after):
    tracker, plant, last = taught()
    state, t = meter(last), last + 600
    if before[1] != "heating":  # reach the idle state, answered by the meter
        judge(tracker, plant, state, t + 60, [device(t + 60, *before)])
        state = meter(t + 90, "12")
    judge(tracker, plant, state, t + 100, [device(t + 60, *before)])
    assert plant.pending is False
    moved = [device(t + 120, *after, setpoint=22.5, fan_mode="60%")]
    for now in (t + 150, t + 3000):
        result = judge(tracker, plant, state, now, moved)
        assert result["status"] in ("fresh", "stable")
        assert plant.pending is False


def test_a_reliably_answered_kind_of_flip_without_answer_is_suspicious():
    tracker, plant, last = taught()
    t = last + 3600
    state, idle = unanswered_stop(tracker, plant, meter(last), t)
    waiting = judge(tracker, plant, state, t + 30, idle)
    # Within the reaction window: still a control value, no learning label.
    assert waiting["status"] == "stable"
    assert plant.pending is True
    late = judge(tracker, plant, state, t + plant.window_s + 30, idle)
    assert (late["status"], late["reason"]) == ("stale", "change_expected")
    answer = meter(t + plant.window_s + 40, "12")
    back = judge(tracker, plant, answer, t + plant.window_s + 45, idle)
    assert back["status"] in ("fresh", "stable")
    assert plant.pending is False


def test_too_few_answers_never_make_silence_suspicious():
    tracker, plant, last = taught(answers=2)
    t = last + 3600
    state, idle = unanswered_stop(tracker, plant, meter(last), t)
    late = judge(tracker, plant, state, t + plant.window_s + 30, idle)
    assert (late["status"], late["reason"]) == ("stable", "stable_context")
    assert plant.pending is False


def test_jitter_is_no_answer_and_dead_band_flips_make_the_kind_unreliable():
    """hvac_action derived from setpoint vs temperature flips in the dead
    band without any power change; the meter only jitters. At most one stale
    episode per kind, then such silence is no longer evidence."""
    tracker, plant, last = taught()
    t = last + 3600
    state, idle = unanswered_stop(tracker, plant, meter(last), t, reply="501")
    assert judge(tracker, plant, state, t + 60, idle)["status"] == "fresh"
    assert plant.pending is True  # a 6 W jitter does not answer a stop
    late = judge(tracker, plant, state, t + 3000, idle)
    assert (late["status"], late["reason"]) == ("stale", "change_expected")
    # The unit flips back: net zero, the open stop cancels out.
    back = judge(tracker, plant, state, t + 3030, [device(t + 3010)])
    assert back["status"] == "stable" and plant.pending is False
    # The next dead-band stop: 3 of 4 stops answered, no longer suspicious.
    t += 2 * 3600
    state, idle = unanswered_stop(tracker, plant, state, t)
    quiet = judge(tracker, plant, state, t + plant.window_s + 30, idle)
    assert (quiet["status"], quiet["reason"]) == ("stable", "stable_context")
    assert plant.summary()["stop_answers"] == "3/5"


def test_a_flip_that_reverses_before_the_next_report_cancels_out():
    """Short cycling: active -> idle -> active between two meter reports."""
    tracker, plant, last = taught()
    t = last + 3600
    state, idle = unanswered_stop(tracker, plant, meter(last), t)
    judge(tracker, plant, state, t + 60, idle)
    back = [device(t + 120)]
    judge(tracker, plant, state, t + 150, back)
    assert plant.pending is False
    late = judge(tracker, plant, state, t + 120 + plant.window_s + 30, back)
    assert (late["status"], late["reason"]) == ("stable", "stable_context")
    assert plant.summary()["stop_answers"] == "3/3"


def test_a_flip_the_meter_never_answered_is_learned_as_silent():
    """Until the meter has answered stops, a silent stop is confirmation, not
    a fault; only inside the reaction window is the label withheld."""
    tracker, plant = started()
    judge(tracker, plant, meter(30), 600, [device(600)])
    idle = [device(630, action="idle")]
    assert judge(tracker, plant, meter(30), 660, idle)["status"] == "stable"
    assert plant.pending is True
    late = judge(tracker, plant, meter(30), 630 + plant.window_s + 30, idle)
    assert (late["status"], late["reason"]) == ("stable", "stable_context")
    assert plant.pending is False


def polled(tracker, plant, t, last, meter_at=None):
    """The unit is polled every 120 s up to t - 120 in the old state; the
    meter optionally steps down once in between."""
    state = meter(last)
    for poll in range(t - 1200, t - 119, 120):
        if meter_at is not None and poll >= meter_at > poll - 120:
            state = meter(meter_at, "12")
        judge(tracker, plant, state, poll, [device(t - 3000, reported=poll)])
    return state


def test_only_a_report_after_the_last_old_state_answers_the_change():
    """A polled climate entity may show a stop after the meter did; a step
    before the unit's last report in the old state is no answer."""
    tracker, plant, last = taught()
    t = last + 3600
    # The meter steps 10 min before the stop: unrelated, it may die there.
    state = polled(tracker, plant, t, last, meter_at=t - 600)
    idle = [device(t, action="idle")]
    assert judge(tracker, plant, state, t + 30, idle)["status"] == "stable"
    assert plant.pending is True
    late = judge(tracker, plant, state, t + plant.window_s + 30, idle)
    assert (late["status"], late["reason"]) == ("stale", "change_expected")
    # A meter step after the unit's last old-state poll answers it.
    tracker, plant, last = taught()
    t = last + 3600
    polled(tracker, plant, t, last)
    idle = [device(t, action="idle")]
    result = judge(tracker, plant, meter(t - 60, "12"), t + plant.window_s + 30, idle)
    assert result["status"] in ("fresh", "stable")
    assert plant.pending is False


def test_units_flipping_together_keep_their_own_pending_flips():
    tracker, plant, last = taught()
    t = last + 3600
    other = "climate.other"
    both = [device(t - 30), device(t - 30, entity=other)]
    judge(tracker, plant, meter(last), t - 30, both)
    # Both units stop in one cycle; one meter step answers both.
    stopped = [device(t, action="idle"), device(t, action="idle", entity=other)]
    judge(tracker, plant, meter(last), t + 10, stopped)
    assert plant.summary()["pending_flips"] == 2
    judge(tracker, plant, meter(t + 40, "12"), t + 45, stopped)
    assert plant.summary()["pending_flips"] == 0
    # One unit starts, the other only later; the first step answers only one.
    first = [device(t + 600), device(t, action="idle", entity=other)]
    judge(tracker, plant, meter(t + 40, "12"), t + 600, first)
    judge(tracker, plant, meter(t + 640, "300"), t + 645, first)
    second = [device(t + 600), device(t + 1000, entity=other)]
    judge(tracker, plant, meter(t + 640, "300"), t + 1005, second)
    assert plant.summary()["pending_flips"] == 1
    assert plant.pending is True


def test_unknown_units_are_left_out_of_the_judgement():
    tracker, plant, last = taught()
    t = last + 3600
    other = device(t, "unavailable", None, entity="climate.other")
    judge(tracker, plant, meter(last), t - 30, [device(t - 30), other])
    idle = [device(t, action="idle"), other]
    late = judge(tracker, plant, meter(last), t + plant.window_s + 30, idle)
    assert (late["status"], late["reason"]) == ("stale", "change_expected")
    # The unknown unit never caps the silence at the 30 min bootstrap.
    tracker, plant = started()
    still = [device(3600), other]
    assert judge(tracker, plant, meter(30), 2 * 3600, still)["status"] == "stable"


def test_units_without_hvac_action_leave_the_plant_context_inert():
    tracker, plant = started()
    silent = SimpleNamespace(**vars(device(600)))
    silent.attributes = {"temperature": 24}
    judge(tracker, plant, meter(30), 600, [silent])
    assert plant.summary()["units"] == 1
    assert plant.summary()["units_with_activity"] == 0


def test_reaction_window_is_learned_from_answered_changes():
    tracker, plant = started()
    assert plant.window_s == cadence.MAX_INTERVAL_S  # bootstrap
    t = 600
    for _ in range(2):
        t = stop_answered(tracker, plant, t + 3600)
    assert plant.window_s == pytest.approx(
        max(cadence.GAP * 40, cadence.fresh_s(tracker.typical()))
    )
    assert plant.window_s < cadence.MAX_INTERVAL_S


def test_first_report_after_start_or_outage_is_a_startup_value():
    # Set up while HA was already running: the first report is a real one.
    tracker, plant = seeded(), PlantChange()
    assert judge(tracker, plant, meter(0, "501"), 5)["startup_value"] is False
    tracker, plant = seeded(), PlantChange()
    tracker.expect_restore()
    first = judge(tracker, plant, meter(0, "501"), 5)
    assert first["startup_value"] is True
    assert judge(tracker, plant, meter(0, "501"), 600)["startup_value"] is True
    real = judge(tracker, plant, meter(900, "507"), 905)
    assert real["startup_value"] is False
    # The restore write -> first real report span is no cadence evidence.
    assert real["cadence_samples"] == 0
    missing = SimpleNamespace(**{**vars(meter(900)), "state": "unavailable"})
    judge(tracker, plant, missing, 1000)
    again = judge(tracker, plant, meter(1100, "507"), 1101)
    assert again["startup_value"] is True


def test_heartbeat_meter_missing_beats_is_stale():
    tracker, plant = QualityTracker(), PlantChange()
    reports = [
        (-600, "0"),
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
    changed, last = 0, None
    for seconds, value in reports:
        # Home Assistant keeps last_changed when a report repeats the value.
        changed, last = seconds if value != last else changed, value
        state = meter(seconds, value, changed)
        result = judge(tracker, plant, state, seconds)
    assert result["pattern"] == "on_change"
    assert result["heartbeat_s"] == pytest.approx(600)
    one = judge(tracker, plant, meter(3741, "12", 3141), 3741 + 2 * 600 + 30)
    assert one["status"] in ("fresh", "stable")
    missed = judge(tracker, plant, meter(3741, "12", 3141), 3741 + 2.5 * 600 + 30)
    assert (missed["status"], missed["reason"]) == ("stale", "heartbeat_missed")


def burst_meter(spans, start=0):
    tracker, plant = QualityTracker(), PlantChange()
    t, value = start, 0
    for span in spans:
        for _ in range(10):  # a burst of 10 reports, 20 s apart
            value += 1
            judge(tracker, plant, meter(t, str(value)), t)
            t += 20
        judge(tracker, plant, meter(t - 20, str(value)), t - 20 + span - 1)
        t += span
    return tracker, plant, t, value


def test_a_value_that_returned_between_polls_is_no_heartbeat():
    """Jitter 343 > 352 > 343 W inside one poll looks like a repeated value."""
    tracker, plant = seeded(), PlantChange()
    last = 0
    for i, step in enumerate((31, 240, 62, 121, 30, 390, 90, 59, 180, 33)):
        last += step
        judge(tracker, plant, meter(last, ("343", "352")[i % 2]), last)
    for step in (74, 41, 88, 133, 59, 74):
        # Every report changed the value, although each poll reads the same.
        last += step
        result = judge(tracker, plant, meter(last, "343"), last)
    assert result["pattern"] == "on_change" and result["heartbeat_s"] is None
    silent = judge(tracker, plant, meter(last, "343"), last + 1500)
    assert silent["status"] == "stable"


def test_live_long_silences_outlast_report_bursts():
    """Ramps fill the 32-interval history quickly; the longest quiet spans seen
    must still bound plausible silence."""
    tracker, plant, t, value = burst_meter((7000, 6000, 7500, 6500, 7200, 6800))
    result = judge(tracker, plant, meter(t - 6800, str(value)), t)
    assert result["quiet_max_s"] == pytest.approx(1.5 * 7500, abs=40)


def test_long_silences_age_out_after_a_day():
    tracker, plant, t, value = burst_meter((7000,) + (1100,) * 70)
    result = judge(tracker, plant, meter(t - 1100, str(value)), t)
    assert result["quiet_max_s"] == pytest.approx(cadence.MAX_INTERVAL_S)


def test_room_seed_still_expires_with_live_history():
    """The long-quiet memory is the meter's; a room sensor's Recorder seed
    keeps its old expiry after six live intervals."""
    tracker = QualityTracker()
    tracker.seed("sensor.room", 60, "on_change", 5 * 3600)

    def room(seconds, value):
        return SimpleNamespace(
            entity_id="sensor.room",
            state=value,
            last_reported=at(seconds),
            last_changed=at(seconds),
            attributes={"unit_of_measurement": "°C"},
        )

    first = tracker.observe(room(0, "20.0"), at(0), room=True)
    assert first["quiet_max_s"] == pytest.approx(6 * 3600)
    for k in range(1, 8):
        result = tracker.observe(room(60 * k, f"20.{k % 2}"), at(60 * k), room=True)
    assert result["quiet_max_s"] == pytest.approx(cadence.MAX_INTERVAL_S)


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


def set_action(hass, action):
    state = hass.states.get(CLIMATE)
    hass.states.async_set(
        CLIMATE, state.state, {**state.attributes, "hvac_action": action}
    )


async def run(hass, entry, freezer, minutes, events=None, real_report=True):
    """The meter comes back from an outage with its restored 501 W, then
    (optionally) jitters irregularly around a steady 507 W; everything else
    keeps reporting every 120 s."""
    events = dict(events or {})
    hass.states.async_set(OUTDOOR, "10", ROOM_ATTRS)
    hass.states.async_set(METER, "400", WATTS)
    await refresh(hass, entry)
    hass.states.async_set(METER, "unavailable", WATTS)
    await refresh(hass, entry)
    freezer.tick(timedelta(seconds=30))
    hass.states.async_set(METER, "501", WATTS)
    await refresh(hass, entry)
    freezer.tick(timedelta(seconds=30))
    if real_report:
        for gap, value in ((37, "503"), (90, "505"), (45, "501"), (150, "499")):
            for pause, jitter in ((gap, value), (60 + gap // 3, "507")):
                hass.states.async_set(METER, jitter, WATTS)
                await refresh(hass, entry)
                freezer.tick(timedelta(seconds=pause))
    elapsed = 0
    while elapsed <= minutes * 60:
        if elapsed in events:
            events[elapsed]()
        hass.states.async_set(ROOM, "22.1", ROOM_ATTRS)
        hass.states.async_set(OUTDOOR, "10", ROOM_ATTRS)
        state = hass.states.get(CLIMATE)
        hass.states.async_set(CLIMATE, state.state, dict(state.attributes))
        hass.states.async_set(GATE, "on")
        await hass.async_block_till_done()
        await refresh(hass, entry)
        freezer.tick(timedelta(seconds=120))
        elapsed += 120


def outcome(hass, entry):
    coordinator = entry.runtime_data
    native = coordinator.native
    return (
        coordinator.input_quality[METER],
        native.mpc.diagnostics,
        native.mpc.meter,
        native.fan.watts,
        coordinator.data[0]["power_quality"],
    )


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_silent_on_change_meter_keeps_mpc_and_fan_supplied(
    hass, fan_plant, freezer
):
    entry, *_ = fan_plant
    await seed_meter(hass, entry)
    await run(hass, entry, freezer, 40)
    quality, decision, meter_frame, fan_watts, shown = outcome(hass, entry)
    assert (quality["status"], quality["reason"]) == ("stable", "stable_context")
    assert decision.get("input_issue") != "power"
    assert meter_frame["power_w"] == 507
    assert meter_frame["power_fresh"] is True
    assert fan_watts == 507
    assert shown["status"] == "stable" and shown["reason"] == "stable_context"
    assert shown["plant_context"]["units_with_activity"] == 1


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_restored_value_after_outage_is_a_control_value_but_no_label(
    hass, fan_plant, freezer
):
    entry, *_ = fan_plant
    await seed_meter(hass, entry)
    await run(hass, entry, freezer, 10, real_report=False)
    quality, _, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert (quality["status"], quality["reason"]) == ("last_known", "startup_value")
    assert meter_frame["power_w"] == 501 and meter_frame["power_fresh"] is False
    assert fan_watts is None


def learned_stop(hass):
    """The meter has reliably answered three stops and starts, then the unit
    stops at 46 min and the meter stays silent."""
    events = {46 * 60: lambda: set_action(hass, "idle")}
    for start in (240, 840, 1440):
        events[start] = lambda: set_action(hass, "idle")
        events[start + 120] = lambda: hass.states.async_set(METER, "12", WATTS)
        events[start + 240] = lambda: set_action(hass, "heating")
        events[start + 360] = lambda: hass.states.async_set(METER, "507", WATTS)
    return events


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_unanswered_stop_withholds_labels_then_drops_power(
    hass, fan_plant, freezer
):
    entry, *_ = fan_plant
    await seed_meter(hass, entry)
    await run(hass, entry, freezer, 48, learned_stop(hass))
    quality, _, meter_frame, fan_watts, _ = outcome(hass, entry)
    # Inside the reaction window: control keeps 507 W, learning does not.
    assert (quality["status"], quality["reason"]) == ("last_known", "awaiting_response")
    assert meter_frame["power_w"] == 507 and meter_frame["power_fresh"] is False
    assert fan_watts is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_operating_change_without_meter_answer_drops_power(
    hass, fan_plant, freezer
):
    entry, *_ = fan_plant
    await seed_meter(hass, entry)
    await run(hass, entry, freezer, 80, learned_stop(hass))
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert (quality["status"], quality["reason"]) == ("stale", "change_expected")
    assert decision["input_issue"] == "power"
    assert meter_frame["power_fresh"] is False
    assert fan_watts is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_silence_beyond_quiet_max_drops_power(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    await seed_meter(hass, entry, SHORT)
    await run(hass, entry, freezer, 80)  # quiet max: 1.5 x 3033 s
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
    hass, fan_plant, state, attrs
):
    entry, *_ = fan_plant
    hass.states.async_set(OUTDOOR, "10", ROOM_ATTRS)
    hass.states.async_set(METER, state, attrs)
    await refresh(hass, entry)
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert quality["status"] == "missing" and quality["weight"] == 0
    assert decision["input_issue"] == "power"
    assert meter_frame["power_w"] is None and meter_frame["power_fresh"] is False
    assert fan_watts is None


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_fresh_report_works_as_before(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    events = {240: lambda: hass.states.async_set(METER, "370", WATTS)}
    await run(hass, entry, freezer, 4, events)
    quality, decision, meter_frame, fan_watts, _ = outcome(hass, entry)
    assert quality["status"] == "fresh"
    assert decision.get("input_issue") != "power"
    assert meter_frame["power_w"] == 370 and meter_frame["power_fresh"] is True
    assert fan_watts == 370


async def test_coordinator_set_up_during_ha_start_expects_a_restored_meter(hass):
    from homeassistant.core import CoreState

    from integration_tests.test_thermal import make_coordinator

    hass.set_state(CoreState.starting)
    coordinator = make_coordinator(hass, power_sensor=METER)
    assert coordinator.restore_expected is True
    hass.states.async_set(METER, "507", WATTS)
    coordinator._judge_power(coordinator.config_entry.data, dt_util.utcnow())
    assert coordinator.input_quality[METER]["reason"] == "startup_value"
    assert coordinator.power == (507, None)
