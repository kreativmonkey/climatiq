"""Standalone occupancy tests, including during cold start without HA."""

import json
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

spec = spec_from_file_location(
    "occupancy",
    Path(__file__).resolve().parents[1]
    / "custom_components/climatiq/core/occupancy.py",
)
occupancy = module_from_spec(spec)
spec.loader.exec_module(occupancy)

NOW = 1_800_000_000
PROBE = "sensor.study"
UNIT = dict(
    entity="climate.study",
    temperature=PROBE,
    room_c=21,
    reported_ts=NOW,
    mode="heat",
    min_c=21,
    max_c=23,
    kind="air_to_air",
    fan=20,
    setpoint_c=22,
)
PROFILE = dict(loss_per_h=0.04, heat_k_h=2, confidence=1, samples=42)
FRAME = dict(ts=NOW, outdoor_c=1, power_w=800, units=[UNIT])
TRIP = dict(mode="vacation", return_ts=NOW + 6 * 3600)


def zone(settings=TRIP, frame=FRAME, profile=PROFILE, slots=(), export=None):
    result = occupancy.plan(settings, frame, {PROBE: profile}, slots, export)
    json.dumps(result, allow_nan=False)
    return result["zones"][PROBE]


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"mode": "vacation"},
        dict(TRIP, return_ts=NOW),
        dict(TRIP, mode="away", return_ts=NOW - 1),
        dict(TRIP, return_ts=float("nan")),
        dict(TRIP, floor_c=15),
        dict(TRIP, max_recovery_minutes=241),
    ],
)
def test_home_expiry_and_invalid_settings(settings):
    result = occupancy.plan(settings, FRAME, {}, [])
    assert result["mode"] == "home"
    assert result["zones"][PROBE] == dict(
        min_c=21, max_c=23, resume_ts=None, reason="home"
    )


@pytest.mark.parametrize(
    "unit",
    [
        dict(room_c=None),
        dict(room_c=float("nan")),
        dict(fresh=False),  # older than the learned report cadence allows
        dict(reported_ts=None),
        dict(reported_ts=NOW + 1),
        dict(mode="unknown"),
        dict(room_c=17),
    ],
)
def test_bad_sensor_or_floor_keeps_normal_band(unit):
    result = zone(frame=dict(FRAME, units=[dict(UNIT, **unit)]))
    assert (result["min_c"], result["max_c"]) == (21, 23)


@pytest.mark.parametrize(
    "profile",
    [
        {},
        dict(PROFILE, confidence=0.1),
        dict(PROFILE, samples=1),
        dict(PROFILE, loss_per_h=float("inf")),
        dict(PROFILE, heat_k_h=0.6),
    ],
)
def test_no_setback_without_reliable_recovery(profile):
    assert zone(profile=profile)["min_c"] == 21
    assert zone(frame=dict(FRAME, outdoor_c=None))["min_c"] == 21


def test_shared_sensor_intersection_and_no_input_mutation():
    frame = dict(
        FRAME,
        units=[
            UNIT,
            dict(UNIT, kind="radiator", entity="climate.trv", min_c=20, max_c=22),
        ],
    )
    original = deepcopy(frame)
    result = occupancy.plan(TRIP, frame, {PROBE: PROFILE}, [])
    assert list(result["zones"]) == [PROBE]
    assert 18 <= result["zones"][PROBE]["min_c"] < result["zones"][PROBE]["max_c"] < 21
    assert zone({}, frame)["max_c"] == 22
    assert frame == original


def test_recovery_is_included_and_matches_constant_outdoor_solution():
    result = zone()
    baseline = result["options"][0]
    assert baseline["full_load_h"] == pytest.approx(6 * 0.04 * 20 / 2)
    best = result["options"][result["selected"]]
    assert best["min_c"] == 18
    assert 2 < best["recovery_h"] <= 6 - best["resume_h"]
    assert best["recovery_h"] <= best["full_load_h"] < baseline["full_load_h"]
    assert result["resume_ts"] == NOW + 3600 * best["resume_h"]
    assert "savings_eur" not in result


def test_short_notice_restores_normal_band_now():
    result = zone(
        dict(TRIP, return_ts=NOW + 600), dict(FRAME, units=[dict(UNIT, room_c=19)])
    )
    assert result["resume_ts"] == NOW
    assert (result["min_c"], result["max_c"]) == (21, 23)


def test_cheaper_slots_or_surplus_advance_recovery_only_with_known_value():
    flat = [dict(price=0.5, solar_kw=0) for _ in range(24)]
    cheap = deepcopy(flat)
    solar = deepcopy(flat)
    for i in range(12, 18):
        cheap[i]["price"] = 0.01
        solar[i]["solar_kw"] = 2
    regular = zone(slots=flat)
    assert zone(slots=solar) == regular
    for result in (zone(slots=cheap), zone(slots=solar, export=0.01)):
        assert NOW < result["resume_ts"] < regular["resume_ts"]
        assert (
            result["options"][result["selected"]]["full_load_h"]
            > regular["options"][regular["selected"]]["full_load_h"]
        )


def test_undated_away_budget_and_uncertainty_limit_depth():
    settings = dict(mode="away", max_recovery_minutes=15)
    result = zone(settings)
    assert result["resume_ts"] is None
    assert result["min_c"] == pytest.approx(21 - 1.2 * 0.25)
    assert result["min_c"] < result["max_c"] < 21
    assert (
        zone(settings, profile=dict(PROFILE, confidence=0.6))["min_c"] > result["min_c"]
    )
    assert zone(dict(mode="away", max_recovery_minutes=240))["min_c"] >= 20


def test_long_vacation_has_bounded_steps_and_obeys_floor():
    hours = 24 * 365
    result = zone(dict(TRIP, return_ts=NOW + hours * 3600, floor_c=19))
    assert result["min_c"] == 19
    assert NOW + (hours - 8) * 3600 <= result["resume_ts"] < NOW + hours * 3600
    steps, _ = occupancy._window(hours, [], 1, None, 1)
    assert len(steps) <= 152
    assert sum(step[1] for step in steps) == pytest.approx(hours)


def test_reaching_floor_does_not_trigger_premature_recovery():
    result = zone(frame=dict(FRAME, units=[dict(UNIT, room_c=18)]))
    assert result["min_c"] == 18
    assert NOW < result["resume_ts"] < TRIP["return_ts"]


def test_conflicting_shared_limits_leave_devices_on_individual_bounds():
    frame = dict(
        FRAME, units=[UNIT, dict(UNIT, entity="climate.other", min_c=18, max_c=20)]
    )
    result = occupancy.plan(TRIP, frame, {PROBE: PROFILE}, [])
    assert result["zones"] == {}
    assert result["conflicting_limits"] == [PROBE]


def test_forecast_cold_snap_precludes_recovery():
    result = zone(slots=[dict(price=0.1, solar_kw=0, outdoor_c=-35)])
    assert result["reason"] == "insufficient_heat"
    assert (result["min_c"], result["max_c"]) == (21, 23)


def test_plausibly_quiet_sensor_is_reliable_by_hasss_fresh_flag():
    """Fresh is HA's cadence/silence judgement; no fixed age limit here."""
    unit = dict(UNIT, reported_ts=NOW - 7200, fresh=True)
    result = zone(frame=dict(FRAME, units=[unit]))
    assert result["reason"] != "unreliable_sensor"
