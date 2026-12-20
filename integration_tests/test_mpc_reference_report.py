"""Exercise the seven-day comparison of measured and virtual heating."""

import json

import pytest

from custom_components.climatiq.core.reference_report import report

_QUARTER = 900
_WEEK_QUARTERS = 7 * 24 * 4
_NOW = 1_798_000_123


def _rows(count=_WEEK_QUARTERS, **changes):
    start = _NOW - count * _QUARTER
    return [
        {
            "start": start + i * _QUARTER,
            "end": start + (i + 1) * _QUARTER,
            "actual_kwh": 0.5,
            "predicted_kwh": 0.52,
            "reference_kwh": 0.625,
            "supported": True,
            "actual_cold_kh": 0.01,
            "reference_cold_kh": 0.02,
            "actual_hot_kh": 0.01,
            "reference_hot_kh": 0.005,
            "room_error_k": 0.2,
            "actual_eur": 0.2,
            "reference_eur": 0.25,
            "max_eur_kwh": 0.4,
            **changes,
        }
        for i in range(count)
    ]


def test_compares_measured_to_simulated_energy_with_full_signed_prices():
    view = report(_rows(actual_eur=-0.2, reference_eur=-0.25), _NOW)
    assert view["status"] == "comparable"
    assert view["samples"] == _WEEK_QUARTERS
    assert view["coverage_pct"] == 100
    assert view["elapsed_hours"] == 168
    assert view["actual_kwh"] == 336
    assert view["reference_kwh"] == 420
    assert view["savings_kwh"] == 84
    assert view["savings_pct"] == 20
    assert view["savings_eur"] == pytest.approx(-33.6)
    assert view["cost_status"] == "comparable"
    assert view["cost_uncertainty_eur"] == pytest.approx(5.376)
    assert view["actual_cold_kh"] == pytest.approx(6.72)
    assert view["reference_cold_kh"] == pytest.approx(13.44)
    assert view["error_kwh"] == pytest.approx(0.02)
    assert view["uncertainty_kwh"] == pytest.approx(13.44)
    assert json.loads(json.dumps(view, allow_nan=False)) == view


def test_discards_outside_partial_malformed_and_overlapping_quarters():
    rows = _rows()
    valid = rows[3]
    overlapping = dict(valid, start=valid["start"] + 300, end=valid["end"] + 300)
    old = dict(rows[0], start=rows[0]["start"] - 901, end=rows[0]["start"] - 1)
    clipped = dict(rows[0], start=rows[0]["start"] - 450, end=rows[0]["end"] - 450)
    future = dict(rows[-1], start=_NOW, end=_NOW + 900)
    malformed = [
        dict(rows[5], actual_kwh=True),
        dict(rows[6], reference_kwh=float("nan")),
        dict(rows[7], predicted_kwh=float("inf")),
        dict(rows[8], actual_cold_kh=-0.01),
        dict(rows[9], supported=1),
        dict(rows[10], end=rows[10]["end"] + 1),
        dict(rows[11], room_error_k=10**1000),
        None,
    ]
    # The overlap disqualifies both quarters even when input is out of order.
    # The identical retry contributes once, and the conflicting retry neither time.
    conflicting = dict(rows[2], reference_kwh=0.9)
    view = report(
        [
            overlapping,
            future,
            *malformed,
            rows[1],
            old,
            clipped,
            conflicting,
            *rows[:5],
        ],
        _NOW,
    )
    assert view["status"] == "low_coverage"
    assert view["observed_samples"] == view["samples"] == 2
    assert view["elapsed_hours"] == 0.5
    assert view["actual_kwh"] == 1
    assert view["reference_kwh"] == 1.25
    assert view["savings_kwh"] is None


@pytest.mark.parametrize(
    ("rows", "status"),
    [
        ([], "no_data"),
        (_rows(supported=False), "no_support"),
        (_rows(500), "low_coverage"),
    ],
)
def test_distinguishes_empty_unsupported_and_low_coverage(rows, status):
    view = report(rows, _NOW)
    assert view["status"] == status
    assert view["observed_samples"] == len(rows)
    assert view["savings_kwh"] is None
    assert view["savings_pct"] is None
    assert view["savings_eur"] is None


def test_support_limits_totals_and_coverage_to_matched_quarters():
    rows = _rows()
    rows[0]["supported"] = False
    del rows[0]["reference_kwh"]
    view = report(rows, _NOW)
    assert view["status"] == "comparable"
    assert view["observed_samples"] == _WEEK_QUARTERS
    assert view["unsupported_samples"] == 1
    assert view["samples"] == _WEEK_QUARTERS - 1
    assert view["coverage_pct"] == pytest.approx(100 * 671 / 672)
    assert view["actual_kwh"] == 335.5


@pytest.mark.parametrize("missing_price", [None, float("nan"), True])
def test_missing_priced_quarter_leaves_only_energy_savings(missing_price):
    rows = _rows()
    rows[0]["actual_eur"] = missing_price
    view = report(rows, _NOW)
    assert view["status"] == "comparable"
    assert view["savings_kwh"] == 84
    assert view["cost_status"] == "no_price"
    assert view["cost_uncertainty_eur"] is None
    assert view["price_coverage_pct"] == pytest.approx(100 * 671 / 672)
    assert view["actual_eur"] is None
    assert view["reference_eur"] is None
    assert view["savings_eur"] is None


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"predicted_kwh": 0.7}, "poor_fit"),
        ({"room_error_k": 0.6}, "poor_fit"),
        ({"reference_cold_kh": 0.04}, "unequal_comfort"),
        ({"actual_hot_kh": 0.04}, "unequal_comfort"),
        ({"reference_kwh": 0.51}, "uncertain"),
        ({"reference_kwh": 0.49}, "uncertain"),
    ],
)
def test_only_reports_savings_for_comparable_results(changes, status):
    view = report(_rows(**changes), _NOW)
    assert view["status"] == status
    assert view["actual_kwh"] == 336
    assert view["reference_kwh"] is not None
    assert view["savings_kwh"] is None
    assert view["savings_pct"] is None
    if status != "uncertain":
        assert view["cost_status"] == status
        assert view["savings_eur"] is None


def test_cost_comparison_can_pass_within_the_energy_uncertainty():
    view = report(_rows(reference_kwh=0.5), _NOW)
    assert view["status"] == "uncertain"
    assert view["savings_kwh"] is None
    assert view["cost_status"] == "comparable"
    assert view["savings_eur"] == pytest.approx(33.6)


def test_meter_error_at_high_price_can_hide_a_cost_difference():
    rows = _rows(reference_eur=0.205)
    for row in rows[:10]:
        row.update(predicted_kwh=0.7, max_eur_kwh=5)
    view = report(rows, _NOW)
    assert view["status"] == "comparable"
    assert view["cost_status"] == "uncertain"
    assert view["cost_uncertainty_eur"] == pytest.approx(15.296)
    assert view["savings_eur"] is None


def test_opposite_prediction_errors_do_not_cancel():
    rows = _rows(reference_kwh=0.51)
    for i, row in enumerate(rows):
        row["predicted_kwh"] = 0.6 if i % 2 else 0.4
    view = report(rows, _NOW)
    assert view["status"] == "uncertain"
    assert view["error_kwh"] == pytest.approx(0.1)
    assert view["uncertainty_kwh"] == pytest.approx(67.2)


def test_positive_actual_with_zero_reference_has_signed_delta_without_percentage():
    view = report(_rows(reference_kwh=0.0), _NOW)
    assert view["status"] == "comparable"
    assert view["savings_kwh"] == -336
    assert view["savings_pct"] is None
