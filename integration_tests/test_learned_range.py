"""Anonymous physical-time cases for the pure advisory learner."""

from copy import deepcopy
import json

import pytest

from custom_components.climatiq.learned_range import learned_range

DAY = 86400
START = 1_800_000_000


def window(day=0, target=24, temperature=22, *, step=300, duration=2700, **extra):
    start = START + day * DAY
    return [
        [
            start + offset,
            temperature,
            {"mode": "heat", "setpoint_c": target, "outdoor_c": 5, **extra},
        ]
        for offset in range(0, duration + 1, step)
    ]


def history(target=24, days=3, **options):
    return [row for day in range(days) for row in window(day, target, **options)]


def test_three_separate_days_support_only_observed_upper_direction():
    rows = history()
    original = deepcopy(rows)
    result = learned_range(rows, 20, 23, 0.5)
    assert result["margin_c"] == 1
    assert result["directional_margin_c"] == {"raise": 1, "reduce": None}
    assert result["samples"] == 21
    assert result["evidence"]["independent_windows"] == 3
    assert rows == original
    json.dumps(result, allow_nan=False)


def test_reducing_uses_lower_band_not_room_temperature_or_upper_band():
    result = learned_range(history(18), 20, 23, 0.5)
    assert result["margin_c"] == 2
    assert result["directional_margin_c"] == {"raise": None, "reduce": 2}


@pytest.mark.parametrize("step,expected", [(0.5, 1.0), (1, 1.0)])
def test_rounds_down_to_supported_grid(step, expected):
    assert learned_range(history(24.4), 20, 23, step)["margin_c"] == expected


def test_caps_large_repeated_offsets_at_three_kelvin():
    assert learned_range(history(30), 20, 23, 0.5)["margin_c"] == 3


def test_zero_is_evidence_of_no_additional_range_not_missing_data():
    assert learned_range(history(22), 20, 23, 0.5)["margin_c"] == 0
    assert learned_range([], 20, 23, 0.5)["margin_c"] is None


def test_directions_require_their_own_repeated_evidence():
    rows = history() + window(4, 18) + window(5, 18)
    result = learned_range(rows, 20, 23, 0.5)
    assert result["margin_c"] == 1
    assert result["directional_margin_c"]["reduce"] is None


def test_dense_polls_and_one_long_run_cannot_replace_independent_days():
    assert (
        learned_range(window(step=10, duration=7200), 20, 23, 0.5)["margin_c"] is None
    )
    assert learned_range(history(days=2), 20, 23, 0.5)["margin_c"] is None


def test_midnight_is_not_an_independence_reset():
    rows = window(duration=7200)
    rows += [[row[0] + 10800, row[1], dict(row[2])] for row in window(duration=7200)]
    assert learned_range(rows, 20, 23, 0.5)["margin_c"] is None


def test_short_heating_bursts_never_settle():
    assert learned_range(history(duration=2400), 20, 23, 0.5)["margin_c"] is None


def test_five_minute_spacing_works_but_longer_gaps_do_not():
    assert learned_range(history(step=300), 20, 23, 0.5)["margin_c"] == 1
    result = learned_range(history(step=361, duration=3610), 20, 23, 0.5)
    assert result["margin_c"] is None
    assert result["evidence"]["rejected"]["gap"] > 0


def test_missing_middle_sample_cannot_be_bridged():
    rows = [
        row for day in range(3) for index, row in enumerate(window(day)) if index != 5
    ]
    assert learned_range(rows, 20, 23, 0.5)["margin_c"] is None


def test_setpoint_changes_restart_settlement():
    rows = history()
    for index, row in enumerate(rows):
        row[2]["setpoint_c"] += (index % 10) // 3
    assert learned_range(rows, 20, 23, 0.5)["margin_c"] is None


@pytest.mark.parametrize(
    "extra",
    [
        {"mode": "off"},
        {"mode": "unknown"},
        {"hvac_action": "idle"},
        {"compressor_running": False},
        {"defrost": True},
        {"paused": True},
        {"excluded": True},
        {"startup": True},
        {"readback_failed": True},
        {"min_c": 19},
        {"max_c": 24},
        {"outdoor_c": None},
        {"setpoint_c": True},
        {"setpoint_c": float("nan")},
    ],
)
def test_invalid_or_contradictory_states_do_not_teach(extra):
    assert learned_range(history(**extra), 20, 23, 0.5)["margin_c"] is None


@pytest.mark.parametrize(
    "temperature", [19, 24, float("nan"), float("inf"), None, True]
)
def test_outside_or_invalid_room_readings_do_not_teach(temperature):
    assert (
        learned_range(history(temperature=temperature), 20, 23, 0.5)["margin_c"] is None
    )


def test_drift_and_spikes_reject_the_window():
    for spike in (False, True):
        rows = history()
        for index, row in enumerate(rows):
            row[1] += (1 if index % 10 == 6 else 0) if spike else (index % 10) * 0.03
        assert learned_range(rows, 20, 23, 0.5)["margin_c"] is None


def test_one_high_daily_outlier_cannot_expand_range():
    rows = history(days=5) + window(6, 29)
    result = learned_range(rows, 20, 23, 0.5)
    assert result["margin_c"] == 1
    assert result["evidence"]["directions"]["raise"]["rejected_high_outliers"] == 1


def test_many_high_windows_on_one_day_cannot_dominate_other_days():
    rows = history(days=4)
    rows += window(5, 29, duration=20000)
    assert learned_range(rows, 20, 23, 0.5)["margin_c"] == 1


def test_repeated_fresh_room_source_timestamp_is_not_new_evidence():
    rows = history()
    for row in rows:
        row[2]["room_reported_at"] = START
    result = learned_range(rows, 20, 23, 0.5)
    assert result["margin_c"] is None
    assert result["evidence"]["rejected"]["stale_or_repeated_room_report"] > 0


def test_polls_between_genuine_five_minute_reports_do_not_prevent_learning():
    rows = history(step=60)
    for row in rows:
        row[2]["room_reported_at"] = row[0] - (row[0] - START) % 300
    result = learned_range(rows, 20, 23, 0.5)
    assert result["margin_c"] == 1
    assert result["samples"] == 21


def test_frequent_polls_cannot_hide_a_gap_in_the_actual_room_reports():
    rows = history(step=60)
    for row in rows:
        row[2]["room_reported_at"] = row[0] - (row[0] - START) % 600
    assert learned_range(rows, 20, 23, 0.5)["margin_c"] is None


def test_control_changes_between_fresh_reports_still_restart_settling():
    rows = history(step=60)
    for index, row in enumerate(rows):
        row[2]["room_reported_at"] = row[0] - (row[0] - START) % 300
        row[2]["setpoint_c"] += (index // 2) % 2
    assert learned_range(rows, 20, 23, 0.5)["margin_c"] is None


def test_separate_units_do_not_share_samples_and_explicit_mixing_is_rejected():
    first = history(unit_id="a")
    second = history(target=25, days=2, unit_id="b")
    assert learned_range(first, 20, 23, 0.5)["margin_c"] == 1
    assert learned_range(second, 20, 23, 0.5)["margin_c"] is None
    mixed = first + window(4, 25, unit_id="b")
    assert learned_range(mixed, 20, 23, 0.5)["status"] == "invalid_history"


def test_duplicates_are_ignored_and_conflicts_or_unsorted_rows_fail_closed():
    rows = history()
    assert (
        learned_range([row for row in rows for _ in range(2)], 20, 23, 0.5)["samples"]
        == 21
    )
    assert (
        learned_range(list(reversed(rows)), 20, 23, 0.5)["status"] == "invalid_history"
    )
    assert (
        learned_range([rows[0], [rows[0][0], 21, rows[0][2]], *rows[1:]], 20, 23, 0.5)[
            "margin_c"
        ]
        is None
    )


@pytest.mark.parametrize(
    "low,high,step",
    [
        (23, 20, 0.5),
        (20, 20, 0.5),
        (float("nan"), 23, 0.5),
        (20, float("inf"), 1),
        (True, 23, 1),
        (20, 23, True),
        (20, 23, 0.1),
        (20, 23, 2),
    ],
)
def test_invalid_configuration_is_json_safe(low, high, step):
    result = learned_range(history(), low, high, step)
    assert result["status"] == "invalid_config"
    assert result["margin_c"] is None
    json.dumps(result, allow_nan=False)


def test_jittered_room_reports_survive_frequent_refreshes():
    rows = history(step=30, duration=3300)
    for at, _, data in rows:
        day, offset = divmod(at - START, DAY)
        data["room_reported_at"] = START + day * DAY + (offset // 300.1) * 300.1
    assert learned_range(rows, 20, 23, 0.5)["status"] == "supported_observation"


@pytest.mark.parametrize("dense", [False, True])
def test_missed_poll_at_bin_boundary(dense):
    rows = history(step=30 if dense else 300, duration=3300)
    if dense:
        rows = [row for row in rows if (row[0] - START) % DAY != 1530]
    for row in rows:
        day, offset = divmod(row[0] - START, DAY)
        if not dense and offset == 1500:
            row[0] += 59.9
        if dense:
            report = offset // 300 * 300
            if 1500 <= offset < 1560:
                report = 1200
            elif report == 1500:
                report = 1560
            row[2]["room_reported_at"] = START + day * DAY + report
    assert learned_range(rows, 20, 23, 0.5)["status"] == "supported_observation"
