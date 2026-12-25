"""Synthetic per-source reporting quality, independent of HA or live services."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from custom_components.climatiq.quality import (
    CADENCE_WINDOW,
    QualityTracker,
    SiblingEvidence,
)

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(seconds):
    return START + timedelta(seconds=seconds)


def sensor(seconds, *, value="20", changed=0, entity="sensor.synthetic", unit="°C"):
    return SimpleNamespace(
        entity_id=entity,
        state=value,
        last_reported=at(seconds),
        last_changed=at(changed),
        attributes={"unit_of_measurement": unit},
    )


def test_fresh_stable_and_stale_use_reports_not_last_change():
    tracker = QualityTracker()
    assert tracker.observe(sensor(0), at(0))["status"] == "fresh"
    result = tracker.observe(sensor(300), at(300))
    assert result["status"] == "stable"
    assert result["last_change_age_s"] == 300
    assert result["age_s"] == 0
    assert result["weight"] == 1
    assert tracker.observe(sensor(300), at(900))["status"] == "stable"
    assert tracker.observe(sensor(300), at(901))["status"] == "stale"


def test_robust_cadence_ignores_duplicate_polls_and_single_outlier():
    tracker = QualityTracker()
    for seconds in (0, 60, 120, 420, 480, 540, 600):
        result = tracker.observe(sensor(seconds), at(seconds))
        samples = result["cadence_samples"]
        duplicate = tracker.observe(sensor(seconds), at(seconds + 1))
        assert duplicate["cadence_samples"] == samples
    assert result["typical_interval_s"] == 60
    assert result["effective_max_age_s"] == 600
    assert result["late_after_s"] == 180
    late = tracker.observe(sensor(600), at(781))
    assert late["status"] == "late"
    assert late["weight"] == 0.5
    assert tracker.observe(sensor(600), at(1200))["status"] == "late"
    assert tracker.observe(sensor(600), at(1201))["status"] == "stale"


def test_an_outage_does_not_teach_a_slower_cadence():
    tracker = QualityTracker()
    for seconds in range(0, 301, 60):
        tracker.observe(sensor(seconds), at(seconds))
    tracker.observe(None, at(600))
    result = tracker.observe(sensor(3600), at(3600))
    assert result["typical_interval_s"] == 60
    assert result["cadence_samples"] == 5
    assert result["status"] == "stable"


def test_cadence_buffer_is_bounded():
    tracker = QualityTracker()
    for seconds in range(0, 6000, 60):
        result = tracker.observe(sensor(seconds), at(seconds))
    assert result["cadence_samples"] == CADENCE_WINDOW


@pytest.mark.parametrize("max_age", [1, 60, 600, 3600])
def test_optional_max_age_is_configurable(max_age):
    tracker = QualityTracker()
    assert tracker.observe(sensor(0), at(max_age), max_age_s=max_age)["status"] == (
        "fresh"
    )
    result = tracker.observe(sensor(0), at(max_age + 1), max_age_s=max_age)
    assert result["status"] == "stale"
    assert result["weight"] == 0
    assert result["max_age_s"] == max_age


@pytest.mark.parametrize("max_age", [1, 60, 600, 3600])
def test_room_freshness_ignores_max_age_and_bootstraps_at_300(max_age):
    """Until a cadence is learned the room keeps the previous 300 s limit."""
    tracker = QualityTracker()
    room = {"max_age_s": max_age, "room": True}
    assert tracker.observe(sensor(0), at(300), **room)["status"] == "fresh"
    result = tracker.observe(sensor(0), at(301), **room)
    assert result["status"] == "stale"
    assert result["max_age_s"] == 300


@pytest.mark.parametrize(
    "bad", [None, True, 0, -1, 3601, "600", float("nan"), float("inf"), 10**400]
)
def test_invalid_age_configuration_is_explicit(bad):
    with pytest.raises(ValueError):
        QualityTracker().observe(sensor(0), at(0), max_age_s=bad)


@pytest.mark.parametrize(
    "value", [None, True, "unknown", "unavailable", "nan", "inf", "-inf", "", 10**400]
)
def test_bad_sensor_values_are_missing_and_json_safe(value):
    result = QualityTracker().observe(sensor(0, value=value), at(0))
    assert result["status"] == "missing"
    assert result["weight"] == 0
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "mutation",
    [
        {"last_reported": None},
        {"last_reported": START.replace(tzinfo=None)},
        {"last_changed": at(1)},
        {"last_reported": at(1)},
    ],
)
def test_bad_or_future_timestamps_are_not_healthy(mutation):
    state = sensor(0)
    for name, value in mutation.items():
        setattr(state, name, value)
    result = QualityTracker().observe(state, at(0))
    assert result["status"] == "suspect"
    assert result["weight"] == 0
    json.dumps(result, allow_nan=False)


def test_clock_reversal_and_old_snapshots_do_not_create_cadence():
    tracker = QualityTracker()
    tracker.observe(sensor(300), at(300))
    assert tracker.observe(sensor(0), at(301))["status"] == "suspect"
    assert tracker.observe(sensor(0), at(0))["reason"] == "clock_reversed"
    assert tracker.observe(sensor(60), at(60))["typical_interval_s"] is None


def test_same_report_cannot_have_a_different_value():
    tracker = QualityTracker()
    tracker.observe(sensor(0), at(0))
    assert tracker.observe(sensor(0, value="21"), at(1))["status"] == "suspect"


@pytest.mark.parametrize("change", [{"entity": "sensor.other"}, {"unit": "°F"}])
def test_source_and_unit_changes_do_not_inherit_cadence(change):
    tracker = QualityTracker()
    for seconds in range(0, 241, 60):
        tracker.observe(sensor(seconds), at(seconds))
    result = tracker.observe(sensor(300, **change), at(300))
    assert result["typical_interval_s"] is None
    assert result["cadence_samples"] == 0


def heating_run(**overrides):
    tracker = QualityTracker()
    for seconds in range(0, 3601, 60):
        context = dict(
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=20 + min(2, seconds / 900),
        )
        context.update(overrides)
        result = tracker.observe(sensor(seconds), at(seconds), **context)
    return tracker, result


def test_repeated_frozen_room_requires_sustained_independent_response():
    tracker = QualityTracker()
    for seconds in range(0, 3601, 60):
        result = tracker.observe(
            sensor(seconds),
            at(seconds),
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=20 + min(2, seconds / 900),
        )
        if seconds < 3600:
            assert result["status"] != "suspect"
    assert result["status"] == "suspect"
    assert result["reason"] == "frozen_with_response"
    assert 0 < result["weight"] < 1
    recovered = tracker.observe(
        sensor(3660, value="20.1", changed=3660),
        at(3660),
        room=True,
        heating=True,
        setpoint_c=24,
        internal_c=22,
    )
    assert recovered["status"] == "fresh"
    assert recovered["weight"] == 1


@pytest.mark.parametrize(
    "context",
    [
        {"room": False},
        {"heating": False},
        {"heating": 1},
        {"setpoint_c": None},
        {"setpoint_c": 20.5},
        {"internal_c": None},
        {"internal_c": 22},
        {"internal_c": float("nan")},
    ],
)
def test_constant_room_without_independent_response_is_not_suspect(context):
    _, result = heating_run(**context)
    assert result["status"] == "stable"
    assert result["weight"] == 1


def test_internal_spike_or_interrupted_heat_does_not_imply_a_frozen_room():
    for interrupted in (True, False):
        tracker = QualityTracker()
        for seconds in range(0, 3601, 60):
            result = tracker.observe(
                sensor(seconds),
                at(seconds),
                room=True,
                heating=not (interrupted and seconds == 1800),
                setpoint_c=24,
                internal_c=(22 if seconds == 1800 else 20),
            )
        assert result["status"] == "stable"


def test_missing_reports_and_polling_do_not_manufacture_freeze_evidence():
    tracker = QualityTracker()
    for seconds in range(0, 3601, 60):
        result = tracker.observe(
            sensor(0),
            at(seconds),
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=22,
        )
        assert result["reason"] != "frozen_with_response"
    assert result["status"] == "stale"


@pytest.mark.parametrize(
    ("unit", "value"), [("°C", "20"), ("°F", "68"), ("K", "293.15")]
)
def test_room_evidence_uses_celsius_not_raw_sensor_units(unit, value):
    tracker = QualityTracker()
    for seconds in range(0, 3601, 60):
        result = tracker.observe(
            sensor(seconds, unit=unit, value=value),
            at(seconds),
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=20 + min(2, seconds / 900),
        )
    assert result["status"] == "suspect"
    json.dumps(result, allow_nan=False)


def test_diagnostics_contain_no_entity_ids_or_measurement_values():
    result = QualityTracker().observe(sensor(0), at(0))
    assert "sensor.synthetic" not in json.dumps(result)
    assert set(result) == {
        "status",
        "age_s",
        "weight",
        "typical_interval_s",
        "cadence_samples",
        "max_age_s",
        "effective_max_age_s",
        "last_change_age_s",
        "late_after_s",
        "reason",
    }
    room = QualityTracker().observe(sensor(0), at(0), room=True)
    assert set(room) - set(result) == {
        "silent",
        "silent_after_s",
        "pattern",
        "heartbeat_s",
        "resolution_k",
        "expected_next_s",
        "silence",
        "quiet_max_s",
    }


def test_frozen_episode_survives_interim_polls_before_internal_rise():
    tracker = QualityTracker()
    for seconds in range(0, 3601, 30):
        result = tracker.observe(
            sensor(seconds // 60 * 60),
            at(seconds),
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=20 + min(2, seconds / 900),
        )
        if seconds < 3600:
            assert result["reason"] != "frozen_with_response"
    assert result["reason"] == "frozen_with_response"


def test_interim_response_dip_restarts_response_duration_only():
    tracker = QualityTracker()
    for seconds in range(0, 4501, 30):
        internal = 20 + min(2, seconds / 900)
        if seconds == 2670:
            internal = 21
        result = tracker.observe(
            sensor(seconds // 60 * 60),
            at(seconds),
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=internal,
        )
        if seconds < 4500:
            assert result["reason"] != "frozen_with_response"
    assert result["reason"] == "frozen_with_response"


def test_interim_spikes_cannot_start_response_evidence():
    tracker = QualityTracker()
    for seconds in range(0, 5401, 30):
        result = tracker.observe(
            sensor(seconds // 60 * 60),
            at(seconds),
            room=True,
            heating=True,
            setpoint_c=24,
            internal_c=22 if seconds % 60 else 20,
        )
        assert result["reason"] != "frozen_with_response"


def test_fast_room_cadence_uses_the_poll_floor():
    tracker = QualityTracker()
    for seconds in (0, 10, 20, 30):
        tracker.observe(sensor(seconds, changed=seconds), at(seconds), room=True)
    result = tracker.observe(sensor(30, changed=30), at(90), room=True)
    assert result["status"] == "fresh"
    assert result["effective_max_age_s"] == 60
    stale = tracker.observe(sensor(30, changed=30), at(91), room=True)
    assert stale["status"] == "stale"
    # Pattern still unknown: the 30 min bootstrap alert applies.
    assert stale["silent"] is False


def wet(seconds, **kwargs):
    return sensor(seconds, entity="sensor.humidity", unit="%", value="50", **kwargs)


def sibling_ready():
    tracker = SiblingEvidence()
    assert not tracker.observe(sensor(0), wet(10), "device", at(10))
    assert tracker.observe(sensor(0), wet(130), "device", at(130))
    return tracker


def test_sibling_distinct_reports_not_value_changes_or_poll_counts():
    tracker = SiblingEvidence()
    assert not tracker.observe(sensor(0), wet(10), "device", at(10))
    for seconds in range(11, 130):
        assert not tracker.observe(sensor(0), wet(10), "device", at(seconds))
    assert not tracker.observe(sensor(0), wet(129), "device", at(129))
    assert tracker.observe(sensor(0), wet(130), "device", at(130))
    assert tracker.observe(sensor(0), wet(130), "device", at(730))
    assert not tracker.observe(sensor(0), wet(130), "device", at(730.001))


def test_sibling_new_temperature_and_old_humidity_do_not_count():
    tracker = sibling_ready()
    assert not tracker.observe(sensor(140), wet(130), "device", at(140))
    assert not tracker.observe(sensor(140), wet(150), "device", at(150))
    assert tracker.observe(sensor(140), wet(270), "device", at(270))
    assert not tracker.observe(sensor(270), wet(270), "device", at(270))


@pytest.mark.parametrize("gap, expected", [(600, True), (600.001, False)])
def test_sibling_report_gap_boundaries(gap, expected):
    tracker = SiblingEvidence()
    tracker.observe(sensor(0), wet(10), "device", at(10))
    assert tracker.observe(sensor(0), wet(10 + gap), "device", at(10 + gap)) is expected


def test_sibling_long_poll_outage_requires_new_sequence():
    tracker = sibling_ready()
    assert not tracker.observe(sensor(0), wet(730), "device", at(731))
    assert tracker.observe(sensor(0), wet(850), "device", at(850))


@pytest.mark.parametrize(
    "mutation",
    [
        {"state": "unknown"},
        {"state": "unavailable"},
        {"state": "nan"},
        {"state": "inf"},
        {"state": True},
        {"state": "-1"},
        {"state": "100.001"},
        {"last_reported": at(301)},
        {"last_reported": at(-301)},
        {"last_reported": START.replace(tzinfo=None)},
        {"last_changed": at(301)},
        {"last_changed": None},
        {"attributes": {"unit_of_measurement": "g/m³"}},
        {"attributes": {"unit_of_measurement": "%", "restored": True}},
        {"attributes": {"unit_of_measurement": "%", "assumed_state": True}},
    ],
)
def test_sibling_invalid_humidity_forgets(mutation):
    tracker = sibling_ready()
    state = wet(300)
    for key, value in mutation.items():
        setattr(state, key, value)
    assert not tracker.observe(sensor(0), state, "device", at(300))
    assert not tracker.observe(sensor(0), wet(310), "device", at(310))
    assert tracker.observe(sensor(0), wet(430), "device", at(430))


@pytest.mark.parametrize("missing", ["temperature", "humidity", "device"])
def test_sibling_missing_inputs_forget(missing):
    tracker = sibling_ready()
    assert not tracker.observe(
        None if missing == "temperature" else sensor(0),
        None if missing == "humidity" else wet(140),
        None if missing == "device" else "device",
        at(140),
    )
    assert not tracker.observe(sensor(0), wet(150), "device", at(150))


@pytest.mark.parametrize("change", ["device", "temperature_entity", "humidity_entity"])
def test_sibling_source_identity_never_inherits_evidence(change):
    tracker = sibling_ready()
    temp, humidity, device = sensor(0), wet(140), "device"
    if change == "device":
        device = "other"
    elif change == "temperature_entity":
        temp.entity_id = "sensor.other_temperature"
    else:
        humidity.entity_id = "sensor.other_humidity"
    assert not tracker.observe(temp, humidity, device, at(140))


def test_sibling_clock_and_report_reversals():
    tracker = sibling_ready()
    assert not tracker.observe(sensor(0), wet(120), "device", at(140))
    assert not tracker.observe(sensor(0), wet(150), "device", at(150))
    assert not tracker.observe(sensor(0), wet(140), "device", at(140))
    assert not tracker.observe(sensor(0), wet(160), "device", at(160))
    with pytest.raises(ValueError):
        tracker.observe(sensor(0), wet(170), "device", at(170).replace(tzinfo=None))
    assert not tracker.observe(sensor(0), wet(180), "device", at(180))


def test_sibling_same_report_cannot_change_value_and_no_input_mutation():
    tracker = sibling_ready()
    state = wet(130)
    state.state = "51"
    assert not tracker.observe(sensor(0), state, "device", at(140))
    assert state.state == "51" and state.last_reported == at(130)


@pytest.mark.parametrize("flag", ["restored", "assumed_state"])
def test_sibling_invalid_temperature_forgets(flag):
    tracker = sibling_ready()
    temp = sensor(0)
    temp.attributes[flag] = True
    assert not tracker.observe(temp, wet(140), "device", at(140))
    assert not tracker.observe(sensor(0), wet(150), "device", at(150))


def test_sibling_valid_humidity_extremes_and_absolute_time():
    tracker = SiblingEvidence()
    low, high = wet(10), wet(130)
    low.state, high.state = "0", "100"
    local = timezone(timedelta(hours=2))
    assert not tracker.observe(sensor(0), low, "device", at(10).astimezone(local))
    assert tracker.observe(sensor(0), high, "device", at(130).astimezone(local))


def test_sibling_backward_temperature_or_last_change_forgets():
    tracker = sibling_ready()
    assert not tracker.observe(sensor(-1, changed=-1), wet(140), "device", at(140))
    tracker = sibling_ready()
    state = wet(140)
    state.last_changed = at(-1)
    assert not tracker.observe(sensor(0), state, "device", at(140))
    assert not tracker.observe(sensor(0), wet(150), "device", at(150))


def test_sibling_continuous_chain_and_same_source_rejection():
    tracker = SiblingEvidence()
    for seconds in (10, 610, 1210, 1810):
        assert tracker.observe(sensor(0), wet(seconds), "device", at(seconds)) is (
            seconds > 10
        )
    assert not tracker.observe(sensor(0), sensor(1900, unit="%"), "device", at(1900))
    assert not tracker.observe(sensor(0), wet(1910), "device", at(1910))
