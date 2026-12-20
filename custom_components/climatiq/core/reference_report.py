"""Summarize measured heating against a simulated thermostat on matched quarters."""

from itertools import pairwise
from math import fsum, isfinite, sqrt
from sys import float_info

from .mpc_learning import STEP

_WINDOW_SECONDS = 7 * 24 * 3600
_EXPECTED_SAMPLES = _WINDOW_SECONDS // STEP
_MIN_COVERAGE = 0.8
_MAX_ENERGY_ERROR_FRACTION = 0.25
_MAX_ROOM_ERROR_K = 0.5
_MAX_COMFORT_DIFFERENCE_K = 0.05
# Bound products and signed sums of malformed but finite stored values.
_MAX_QUARTER_VALUE = sqrt(float_info.max / (4 * _EXPECTED_SAMPLES))
_TOTAL_FIELDS = (
    "actual_kwh",
    "reference_kwh",
    "actual_cold_kh",
    "reference_cold_kh",
    "actual_hot_kh",
    "reference_hot_kh",
)
_REQUIRED_FIELDS = (*_TOTAL_FIELDS, "predicted_kwh", "room_error_k")
_PRICE_FIELDS = ("actual_eur", "reference_eur")


def _number(value, minimum=0):
    return type(value) in (float, int) and minimum <= value <= _MAX_QUARTER_VALUE


def _quarters(rows, now):
    """Deduplicate identical rows and exclude conflicts and overlapping intervals."""
    quarters = {}
    conflicts = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        start, end = row.get("start"), row.get("end")
        if not (
            _number(start, -_MAX_QUARTER_VALUE)
            and _number(end, -_MAX_QUARTER_VALUE)
            and now - _WINDOW_SECONDS <= start < end <= now
            and end - start == STEP
            and type(row.get("supported")) is bool
            and _number(row.get("actual_kwh"))
        ):
            continue
        if row["supported"] and not all(
            _number(row.get(field)) for field in _REQUIRED_FIELDS
        ):
            continue
        if start in quarters and row != quarters[start]:
            conflicts.add(start)
        quarters[start] = row

    starts = sorted(quarters)
    for left, right in pairwise(starts):
        if quarters[left]["end"] > right:
            conflicts.update((left, right))
    return [quarters[start] for start in starts if start not in conflicts]


def report(rows, now):
    """Return a JSON-ready seven-day comparison for a Unix timestamp in seconds.

    Totals, model errors, prices and savings refer to the same supported quarters.
    Coverage uses the full seven-day window. The absolute meter prediction errors
    define the energy uncertainty scale. The cost scale weights each absolute
    error by the largest absolute marginal price in that quarter.
    """
    observed = _quarters(rows, now) if _number(now, -_MAX_QUARTER_VALUE) else []
    matched = [row for row in observed if row["supported"]]
    count = len(matched)
    coverage = count / _EXPECTED_SAMPLES
    hours = count * STEP / 3600
    result = dict(
        status="no_support" if observed else "no_data",
        cost_status="no_support" if observed else "no_data",
        samples=count,
        observed_samples=len(observed),
        unsupported_samples=len(observed) - count,
        elapsed_hours=hours,
        window_hours=_WINDOW_SECONDS // 3600,
        coverage_pct=coverage * 100,
        price_coverage_pct=0.0,
        actual_eur=None,
        reference_eur=None,
        room_error_k=None,
        error_kwh=None,
        uncertainty_kwh=None,
        cost_uncertainty_eur=None,
        savings_kwh=None,
        savings_pct=None,
        savings_eur=None,
    )
    result.update(dict.fromkeys(_TOTAL_FIELDS))
    if not matched:
        return result

    for field in _TOTAL_FIELDS:
        result[field] = fsum(row[field] for row in matched)
    priced = sum(
        _number(row.get("max_eur_kwh"))
        and all(_number(row.get(field), -_MAX_QUARTER_VALUE) for field in _PRICE_FIELDS)
        for row in matched
    )
    result["price_coverage_pct"] = priced / count * 100
    if priced == count:
        for field in _PRICE_FIELDS:
            result[field] = fsum(row[field] for row in matched)

    errors = [abs(row["predicted_kwh"] - row["actual_kwh"]) for row in matched]
    error = fsum(errors)
    cost_error = None
    if priced == count:
        cost_error = fsum(
            delta * row["max_eur_kwh"]
            for row, delta in zip(matched, errors, strict=True)
        )
        result["cost_uncertainty_eur"] = cost_error
    room_error = fsum(row["room_error_k"] for row in matched) / count
    result.update(
        room_error_k=room_error, error_kwh=error / count, uncertainty_kwh=error
    )
    actual = result["actual_kwh"]
    reference = result["reference_kwh"]
    energy_delta = reference - actual
    comfort_difference = max(
        abs(result["reference_cold_kh"] - result["actual_cold_kh"]),
        abs(result["reference_hot_kh"] - result["actual_hot_kh"]),
    )
    quality = None
    if coverage < _MIN_COVERAGE:
        quality = "low_coverage"
    elif error > _MAX_ENERGY_ERROR_FRACTION * actual or room_error > _MAX_ROOM_ERROR_K:
        quality = "poor_fit"
    elif comfort_difference > _MAX_COMFORT_DIFFERENCE_K * hours:
        quality = "unequal_comfort"
    if quality:
        result.update(status=quality, cost_status=quality)
        return result

    if error > 0 and abs(energy_delta) <= error:
        result["status"] = "uncertain"
    else:
        result["status"] = "comparable"
        result["savings_kwh"] = energy_delta
        if reference > 0:
            savings_pct = energy_delta / reference * 100
            if isfinite(savings_pct):
                result["savings_pct"] = savings_pct
    if cost_error is None:
        result["cost_status"] = "no_price"
    else:
        cost_delta = result["reference_eur"] - result["actual_eur"]
        if cost_error > 0 and abs(cost_delta) <= cost_error:
            result["cost_status"] = "uncertain"
        else:
            result["cost_status"] = "comparable"
            result["savings_eur"] = cost_delta
    return result
