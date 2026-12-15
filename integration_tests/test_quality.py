"""Synthetic per-source reporting quality, independent of HA or live services."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from custom_components.climatiq.quality import CADENCE_WINDOW, QualityTracker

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
def test_optional_max_age_is_configurable_and_room_never_exceeds_300(max_age):
    for room in (False, True):
        tracker = QualityTracker()
        cap = min(max_age, 300) if room else max_age
        assert (
            tracker.observe(sensor(0), at(cap), max_age_s=max_age, room=room)["status"]
            == "fresh"
        )
        result = tracker.observe(sensor(0), at(cap + 1), max_age_s=max_age, room=room)
        assert result["status"] == "stale"
        assert result["weight"] == 0
        assert result["max_age_s"] == cap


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


def test_bursty_room_cadence_keeps_caller_hard_max():
    tracker = QualityTracker()
    for seconds in (0, 10, 20, 30):
        tracker.observe(sensor(seconds, changed=seconds), at(seconds), room=True)
    result = tracker.observe(sensor(30, changed=30), at(330), room=True)
    assert result["status"] == "late"
    assert result["weight"] == 0.5
    assert result["effective_max_age_s"] == 300
    assert (
        tracker.observe(sensor(30, changed=30), at(331), room=True)["status"] == "stale"
    )
