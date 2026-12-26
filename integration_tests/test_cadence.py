"""Learned report cadence: no fixed report-timing limits for room sensors."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.climatiq import cadence
from custom_components.climatiq.quality import QualityTracker

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
CADENCES = (300.1, 360, 600)


def at(seconds):
    return START + timedelta(seconds=seconds)


def sensor(seconds, value="20", changed=0):
    return SimpleNamespace(
        entity_id="sensor.room",
        state=value,
        last_reported=at(seconds),
        last_changed=at(changed),
        attributes={"unit_of_measurement": "°C"},
    )


def observe_cadence(tracker, period, reports, poll=30):
    """Poll every 30 s like the coordinator; the sensor reports every period."""
    result = None
    now = 0.0
    while now <= period * reports:
        latest = period * int(now // period)
        result = tracker.observe(sensor(latest), at(now), room=True)
        now += poll
    return result


@pytest.mark.parametrize("period", CADENCES)
def test_room_tracker_learns_any_realistic_cadence(period):
    tracker = QualityTracker()
    result = observe_cadence(tracker, period, 5)
    assert result["typical_interval_s"] == pytest.approx(period)
    assert result["cadence_samples"] >= 3
    # Just before the next report the room is still fresh, not stale.
    late_poll = tracker.observe(sensor(period * 5), at(period * 6 - 0.5), room=True)
    assert late_poll["status"] in ("fresh", "stable")
    assert late_poll["weight"] == 1


@pytest.mark.parametrize("period", CADENCES)
def test_silent_sensor_is_reported_after_three_missed_reports(period):
    tracker = QualityTracker()
    observe_cadence(tracker, period, 8)  # enough reports to classify as fixed
    last = period * 8
    # One missed report is forgiven, the second one makes the room stale.
    missed = tracker.observe(sensor(last), at(last + 2 * period), room=True)
    assert missed["status"] in ("fresh", "stable")
    assert missed["silent"] is False
    quiet = tracker.observe(sensor(last), at(last + 2.5 * period + 1), room=True)
    assert quiet["status"] == "stale"
    assert quiet["silent"] is False
    silent = tracker.observe(sensor(last), at(last + 3 * period + 1), room=True)
    assert silent["status"] == "stale"
    assert silent["silent"] is True
    assert silent["silent_after_s"] == pytest.approx(min(1800, 3 * period))
    # The cadence survives the silence and the next report is fresh again.
    back = tracker.observe(
        sensor(last + 4 * period), at(last + 4 * period + 1), room=True
    )
    assert back["status"] in ("fresh", "stable")
    assert back["typical_interval_s"] == pytest.approx(period)


def test_seeded_cadence_applies_before_live_learning():
    tracker = QualityTracker()
    tracker.seed("sensor.room", 600)
    first = tracker.observe(sensor(0), at(800), room=True)
    assert first["typical_interval_s"] == 600
    assert first["status"] in ("fresh", "stable")
    tracker = QualityTracker()
    tracker.seed("sensor.other", 600)
    assert tracker.observe(sensor(0), at(800), room=True)["status"] == "stale"


@pytest.mark.parametrize("bad", [None, 0, -1, 1801, float("nan"), True, "300"])
def test_implausible_seed_is_ignored(bad):
    tracker = QualityTracker()
    tracker.seed("sensor.room", bad)
    assert tracker.observe(sensor(0), at(0), room=True)["typical_interval_s"] is None


@pytest.mark.parametrize("period", CADENCES)
def test_recorder_rows_estimate_cadence_from_changes_only(period):
    # Only changed values are rows: many k*T gaps plus a single burst.
    steps = [1, 2, 1, 3, 1, 1, 2, 4, 1]
    stamps, t = [0.0], 0.0
    for k in steps:
        t += k * period
        stamps.append(t)
    stamps.append(t + 2)
    assert cadence.estimate(stamps) == pytest.approx(period)


def test_recorder_estimate_needs_repeated_evidence():
    assert cadence.estimate([]) is None
    assert cadence.estimate([0, 300, 900]) is None
    assert cadence.estimate([0, 4000, 8000, 12000, 16000]) is None


@pytest.mark.parametrize(
    ("period", "fresh", "gap", "silent"),
    [
        (300.1, 750.25, 450.15, 900.3),
        (600, 1500, 900, 1800),
        (10, 60, 15, 180),  # poll floor; silence alert floored at 3 polls x 2
        (1200, 1800, 1800, 1800),  # capped at the last-known horizon
    ],
)
def test_relative_limits(period, fresh, gap, silent):
    assert cadence.fresh_s(period) == pytest.approx(fresh)
    assert cadence.gap_s(period) == pytest.approx(gap)
    assert cadence.silent_s(period) == pytest.approx(silent)
    assert cadence.fresh_s(None) == cadence.BOOTSTRAP_FRESH_S
    assert cadence.silent_s(None) is None


def test_profile_interval_falls_back_to_the_lowest_repeated_interval():
    samples = [[900, 20], [600, 20], [300, 20], [0, 20]]
    assert cadence.interval({"samples": samples}) == 300
    # One interval alone or two unrelated gaps define no cadence.
    assert cadence.interval({"samples": [[600, 20], [0, 20]]}) is None
    assert cadence.interval({"samples": [[900, 20], [600, 20], [0, 20]]}) is None
    assert cadence.interval({"samples": samples, "report_interval_s": 600}) == 600
    assert cadence.interval({"samples": [[0, 20]]}) is None


@pytest.mark.parametrize("period", CADENCES)
def test_run_accepts_jitter_and_rejects_two_missing_reports(period):
    jittered = [[2 * period + 1, 20], [period - 1, 20], [0, 20]]
    assert len(cadence.run(jittered, period)) == 3
    missing = [[4 * period, 20], [3 * period, 20], [0, 20]]
    assert len(cadence.run(missing, period)) == 1


# An on_change thermometer: reports only when its 0.1 K reading changes.
ON_CHANGE = (
    (-2700, "20.4"),  # a quiet 45 min earlier in the history
    (0, "20.5"),
    (60, "20.4"),
    (120, "20.5"),
    (180, "20.4"),
    (300, "20.3"),
    (420, "20.4"),
    (540, "20.3"),
)
# A trained forecast expects no relevant change.
STABLE = {"expected_change_k": 0.02, "forecast_available": True}


def on_change_tracker(**context):
    tracker = QualityTracker()
    for seconds, value in ON_CHANGE:
        result = tracker.observe(
            sensor(seconds, value, changed=seconds), at(seconds), room=True, **context
        )
    return tracker, result


def quiet(tracker, seconds, **context):
    last, value = ON_CHANGE[-1]
    return tracker.observe(
        sensor(last, value, changed=last), at(last + seconds), room=True, **context
    )


def test_fixed_and_on_change_patterns_are_recognized():
    fixed = QualityTracker()
    result = observe_cadence(fixed, 300.1, 8)
    assert result["pattern"] == "fixed"
    assert result["expected_next_s"] == pytest.approx(300.1)
    tracker, result = on_change_tracker(**STABLE)
    assert result["pattern"] == "on_change"
    assert result["resolution_k"] == pytest.approx(0.1)
    assert result["heartbeat_s"] is None
    assert result["expected_next_s"] is None
    assert result["silence"] == "none"
    assert QualityTracker().observe(sensor(0), at(0), room=True)["pattern"] == "unknown"


def test_on_change_heartbeat_is_learned():
    tracker = QualityTracker()
    reports = [
        (-3600, "20.5"),  # an even longer quiet hour earlier
        (0, "20.5"),
        (60, "20.4"),
        (120, "20.5"),
        (1920, "20.5"),
        (1980, "20.4"),
        (3780, "20.4"),
        (3840, "20.5"),
        (5640, "20.5"),
    ]
    for seconds, value in reports:
        state = sensor(seconds, value, changed=min(seconds, 0))
        result = tracker.observe(state, at(seconds), room=True)
    assert result["pattern"] == "on_change"
    assert result["heartbeat_s"] == 1800
    assert result["expected_next_s"] == 1800
    # One missed heartbeat is forgiven, two in a row are not.
    one = tracker.observe(
        sensor(5640, "20.5"), at(5640 + 2 * 1800 + 60), room=True, **STABLE
    )
    assert one["silence"] == "plausible"
    missed = tracker.observe(sensor(5640, "20.5"), at(5640 + 4501), room=True, **STABLE)
    assert (missed["silence"], missed["reason"]) == ("suspicious", "heartbeat_missed")
    alive = tracker.observe(
        sensor(5640, "20.5"), at(5640 + 4502), room=True, sibling_alive=True, **STABLE
    )
    assert alive["silence"] == "plausible"


def test_one_quiet_hour_is_plausible_only_while_no_change_is_expected():
    tracker, _ = on_change_tracker()
    stable = quiet(tracker, 3600, **STABLE)
    assert (stable["status"], stable["silence"]) == ("stable", "plausible")
    assert stable["weight"] == 1
    assert stable["silent"] is False
    assert stable["reason"] == "stable_context"
    # A heated, stable room is the normal quiet case: heating alone is fine.
    assert quiet(tracker, 3600, **STABLE)["silence"] == "plausible"
    changing = quiet(tracker, 3600, expected_change_k=0.15, forecast_available=True)
    assert (changing["status"], changing["silence"]) == ("stale", "suspicious")
    assert changing["reason"] == "change_expected"
    assert changing["silent"] is True


def test_plausible_silence_ends_after_the_longest_quiet_seen():
    tracker, _ = on_change_tracker()
    cap = 1.5 * 2700
    assert quiet(tracker, 600, **STABLE)["quiet_max_s"] == cap
    assert quiet(tracker, cap, **STABLE)["silence"] == "plausible"
    for hours in (cap / 3600 + 0.01, 6, 24, 72):
        result = quiet(tracker, hours * 3600, expected_change_k=None)
        assert (result["status"], result["silence"]) == ("stale", "suspicious")
        assert result["reason"] == "silence_too_long"
        assert result["silent"] is True
        assert result["weight"] == 0


def test_steady_drift_without_repeats_is_not_fixed():
    tracker = QualityTracker()
    for k in range(10):
        result = tracker.observe(
            sensor(300 * k, f"{20 + k / 10:.1f}", changed=300 * k),
            at(300 * k),
            room=True,
        )
    assert result["pattern"] == "unknown"


def test_unknown_pattern_keeps_the_30_minute_alert():
    tracker = QualityTracker()
    tracker.seed("sensor.room", 90)
    tracker.observe(sensor(0), at(0), room=True)
    result = tracker.observe(sensor(0), at(600), room=True, **STABLE)
    assert result["pattern"] == "unknown"
    assert result["silent"] is False
    assert result["silent_after_s"] == 1800


def test_resends_do_not_define_the_cadence():
    assert cadence.estimate([0, 1, 300, 301, 600, 601, 900, 901, 1200]) == 299
    assert cadence.from_samples([[600, 20], [300, 20], [299, 20], [0, 20]]) == 299.5
    tracker = QualityTracker()
    for k in range(6):
        tracker.observe(sensor(300 * k), at(300 * k), room=True)
        tracker.observe(sensor(300 * k + 1), at(300 * k + 1), room=True)
    assert tracker.typical() == 299  # 1 s resends ignored


def burst_rows(period):
    """Recorder change rows of an on_change sensor: ramps and long quiet."""
    stamps, t = [], 0.0
    for index in range(4):
        for _ in range(5):  # a ramp: one change every 30 s
            stamps.append(t)
            t += 30
        t += period * 6 + 7 * (index + 1)  # stable for an arbitrary while
    return stamps


def test_recorder_seeds_pattern():
    fixed_rows = [300.1 * k for k in (0, 1, 2, 4, 5, 6, 9, 10, 11, 14, 15, 18)]
    assert cadence.recorder_profile(fixed_rows)[:2] == (pytest.approx(300.1), "fixed")
    interval, pattern, longest = cadence.recorder_profile(burst_rows(300))
    assert longest == pytest.approx(30 + 1800 + 21)
    assert pattern == "on_change"
    # T is the cadence while changing (a ramp); quiet spans are judged by
    # the pattern and silence context, so T alone never raises an alert.
    assert interval == 30
    tracker = QualityTracker()
    tracker.seed("sensor.room", interval, pattern)
    first = tracker.observe(sensor(0), at(0), room=True)
    assert first["pattern"] == "on_change"
    restart = tracker.observe(sensor(0), at(1200), room=True, **STABLE)
    assert restart["silence"] == "plausible"
    assert restart["silent"] is False


def test_fixed_sensor_missing_one_beat_stays_fresh():
    tracker = QualityTracker()
    observe_cadence(tracker, 300.1, 8)
    last = 300.1 * 8
    result = tracker.observe(
        sensor(last), at(last + 2 * 300.1 + 30), room=True, **STABLE
    )
    assert result["status"] in ("fresh", "stable")
    assert result["silent"] is False


def test_fixed_sensor_missing_two_beats_is_suspicious():
    tracker = QualityTracker()
    observe_cadence(tracker, 300.1, 8)
    last = 300.1 * 8
    result = tracker.observe(
        sensor(last), at(last + 2.5 * 300.1 + 1), room=True, **STABLE
    )
    assert (result["status"], result["silence"]) == ("stale", "suspicious")
    assert result["reason"] == "report_overdue"


@pytest.mark.parametrize("period", CADENCES)
def test_run_forgives_one_missed_report(period):
    jitter = 0.1 * period
    # Jitter, a missed report (2 T) and a missed report with jitter all count.
    for gap in (period + jitter, 2 * period, 2 * period + 4 * jitter):
        samples = [[gap + period, 20], [gap, 20], [0, 20]]
        assert len(cadence.run(samples, period)) == 3
        profile = {"samples": samples, "report_interval_s": period}
        assert gap + period <= cadence.window(profile)
    # Two missed reports in a row (3 T) break the run.
    samples = [[4 * period, 20], [3 * period, 20], [0, 20]]
    assert len(cadence.run(samples, period)) == 1
    # The edge: 2.6 T is more than one missed report with jitter.
    samples = [[3.6 * period, 20], [2.6 * period, 20], [0, 20]]
    assert len(cadence.run(samples, period)) == 1


def test_bridged_run_counts_a_plausible_gap_once():
    samples = [[3720, 20], [3600, 20], [0, 20]]
    assert len(cadence.run(samples, 120)) == 1
    assert len(cadence.run(samples, 120, bridged=True)) == 3
    profile = {"samples": samples, "report_interval_s": 120, "silence": "plausible"}
    assert cadence.bridge_s(profile) == 3600
    assert cadence.window(profile) == 600 + 3600


def test_stripping_silence_drops_the_synthetic_sample():
    from custom_components.climatiq import api

    quiet_unit = {
        "samples": [[3700, 20.4], [3600, 20.3], [0, 20.3]],
        "report_interval_s": 100,
        "silence": "plausible",
        "head_c": 21,
    }
    real = {"samples": [[100, 20.4], [0, 20.3]], "report_interval_s": 100}
    payload = {"request_id": "a" * 32, "full_range": True, "units": [quiet_unit, real]}
    for stripped in (api._without_interval(payload), api._legacy_range(payload)):
        first, second = stripped["units"]
        assert first["samples"] == [[3700, 20.4], [3600, 20.3]]
        assert "silence" not in first and "report_interval_s" not in first
        assert second["samples"] == real["samples"]
    assert quiet_unit["samples"][-1] == [0, 20.3]  # input untouched
    preview_unit = api.without_cadence(quiet_unit)
    assert preview_unit["samples"][-1] == [3600, 20.3]


def test_restart_during_a_long_quiet_period_stays_plausible():
    """Recorder showed hour-long quiet spans; 50 min of silence is normal."""
    interval, pattern, longest = cadence.recorder_profile(burst_rows(600))
    assert longest > 3600
    tracker = QualityTracker()
    tracker.seed("sensor.room", interval, pattern, longest)
    result = tracker.observe(sensor(0), at(50 * 60), room=True, **STABLE)
    assert (result["silence"], result["reason"]) == ("plausible", "stable_context")
    assert result["silent"] is False
    assert result["quiet_max_s"] == pytest.approx(min(6 * 3600, 1.5 * longest))
    unseeded = QualityTracker()
    unseeded.seed("sensor.room", interval, pattern)
    assert (
        unseeded.observe(sensor(0), at(50 * 60), room=True, **STABLE)["reason"]
        == "silence_too_long"
    )


def test_without_any_forecast_plausible_silence_ends_at_30_minutes():
    tracker, _ = on_change_tracker()
    assert quiet(tracker, 1700, expected_change_k=None)["silence"] == "plausible"
    late = quiet(tracker, 1801, expected_change_k=None)
    assert (late["silence"], late["reason"]) == ("suspicious", "silence_too_long")
    assert quiet(tracker, 3600, **STABLE)["silence"] == "plausible"


@pytest.mark.parametrize(
    ("values", "pattern"),
    [
        # Tight cadence, 0.01 K resolution: nearly every report changes.
        ([f"{20 + k / 100:.2f}" for k in range(10)], "fixed"),
        # Tight cadence, 0.1 K resolution, every report changes: a drift.
        ([f"{20 + k / 10:.1f}" for k in range(10)], "unknown"),
        # Tight cadence with repeated values.
        (
            [
                "20.1",
                "20.1",
                "20.2",
                "20.2",
                "20.1",
                "20.1",
                "20.2",
                "20.2",
                "20.1",
                "20.1",
            ],
            "fixed",
        ),
    ],
)
def test_fixed_needs_repeats_or_a_fine_resolution(values, pattern):
    tracker = QualityTracker()
    for k, value in enumerate(values):
        result = tracker.observe(
            sensor(60 * k, value, changed=60 * k), at(60 * k), room=True
        )
    assert result["pattern"] == pattern


def test_head_alone_does_not_extend_plausible_silence_beyond_30_minutes():
    """No thermal forecast: a quiet head (< 1 K) is no evidence for hours."""
    tracker, _ = on_change_tracker()
    head_only = {"expected_change_k": 0.0, "forecast_available": False}
    rising = quiet(tracker, 600, expected_change_k=1.2, forecast_available=False)
    assert (rising["silence"], rising["reason"]) == ("suspicious", "change_expected")
    assert quiet(tracker, 1700, **head_only)["silence"] == "plausible"
    late = quiet(tracker, 1801, **head_only)
    assert (late["silence"], late["reason"]) == ("suspicious", "silence_too_long")
    assert quiet(tracker, 1801, **STABLE)["silence"] == "plausible"


def restarted_rows(period, restarts, hours=24):
    """Recorder rows of a fixed sensor with HA restarts in between.

    Each restart writes unavailable, unknown and the restored value about a
    minute later at an arbitrary phase; real reports then resume on the grid.
    """
    rows = []
    t = 0.0
    step = 0
    while t < hours * 3600:
        rows.append((t, f"{20 + (step % 3) * 0.01:.2f}"))
        step += 1
        t += period * (1 + step % 3)  # unchanged reports are not recorded
    for index in range(restarts):
        start = (index + 1) * hours * 3600 / (restarts + 1) + 17 * index
        rows += [(start, "unavailable"), (start + 1.5, "unknown"), (start + 54, "20.5")]
    return sorted(rows)


@pytest.mark.parametrize("restarts", [0, 2, 5])
@pytest.mark.parametrize("period", [300.1, 600])
def test_recorder_profile_ignores_restart_artefacts(period, restarts):
    segments = cadence.report_segments(restarted_rows(period, restarts))
    interval, pattern, _ = cadence.recorder_profile(segments)
    assert interval == pytest.approx(period)
    assert pattern == "fixed"


def test_report_segments_split_at_invalid_rows_and_drop_the_restored_value():
    rows = [
        (0, "20"),
        (300, "20.1"),
        (500, "unavailable"),
        (501.5, "unknown"),
        (554, "20.1"),  # restored value at an arbitrary phase
        (600, "20.2"),
        (900, "20.3"),
        (1000, "nan"),
        (1010, "20.3"),
    ]
    assert cadence.report_segments(rows) == [[0, 300], [600, 900]]


def test_recorder_profile_ignores_startup_read_bursts():
    """A cyclic 180 s sensor read several times right after each restart."""
    rows, t = [], 0.0
    while t < 24 * 3600:
        rows.append((t, "22.7"))
        t += 180
    for index in range(5):
        start = 3600 * (4 * index + 2) + 41
        rows += [(start, "unavailable"), (start + 60, "22.7")]
        rows += [(start + 60 + extra, "22.7") for extra in (12, 25, 42)]
    interval, _, _ = cadence.recorder_profile(cadence.report_segments(rows))
    assert interval == pytest.approx(180)


def test_live_startup_reads_do_not_override_the_seed():
    """Reads right after a restart are no cadence; the seed stays until real
    reports agree on one."""
    tracker = QualityTracker()
    tracker.seed("sensor.room", 180, "fixed")
    t = 0
    for extra in (0, 13, 39, 77):  # startup reads, then the cyclic grid
        tracker.observe(sensor(t + extra), at(t + extra + 1), room=True)
    assert tracker.typical() == 180
    for k in range(1, 4):
        tracker.observe(sensor(77 + 180 * k), at(77 + 180 * k + 1), room=True)
    assert tracker.typical() == pytest.approx(180)


def live_tracker(intervals, seed=None):
    tracker = QualityTracker()
    if seed:
        tracker.seed("sensor.room", seed)
    t = 0.0
    tracker.observe(sensor(t), at(t + 1), room=True)
    for interval in intervals:
        t += interval
        tracker.observe(sensor(t), at(t + 1), room=True)
    return tracker


def test_live_cadence_is_the_base_interval_in_any_arrival_order():
    # A missed report first, then mostly regular reports with a few misses.
    tracker = live_tracker([600] + [300] * 26 + [600] * 5)
    assert tracker.typical() == pytest.approx(300)


def test_live_cadence_without_seed_falls_back_to_the_median():
    tracker = live_tracker([40, 400, 1500])
    assert tracker.typical() == 400
