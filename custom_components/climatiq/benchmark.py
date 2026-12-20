"""Measured plant intensity and a weather-normalized historical comparison."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from math import isfinite

MEASURED_DAYS = 7
BASELINE_DAYS = 28
MIN_BASELINE_DAYS = 14
# Degree days per 24 hours, used to screen for weather typical of heating.
MIN_HEATING_LOAD = 3.0
MIN_BASELINE_LOAD_SPAN = 2.0
NEARBY_LOAD_TOLERANCE = 2.0
MIN_NEARBY_DAYS = 3
MAX_VALIDATION_ERROR_FRACTION = 0.30


@dataclass(frozen=True)
class HeatingDay:
    energy: float
    degree_days: float
    duration_days: float

    @property
    def load(self) -> float:
        return self.degree_days / self.duration_days

    @property
    def daily_energy(self) -> float:
        return self.energy / self.duration_days


@dataclass(frozen=True)
class Benchmark:
    values: dict[str, float]
    attributes: dict[str, str | int | float]


def comparison_boundaries(end: datetime, baseline_days=BASELINE_DAYS) -> list[datetime]:
    """Use local calendar days, including 23- and 25-hour DST days."""
    return [
        datetime.combine(end.date() - timedelta(days=offset), time(), end.tzinfo)
        for offset in range(baseline_days + MEASURED_DAYS, -1, -1)
    ]


def finite_number(value) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if isfinite(value) else None
    except OverflowError:
        return None


def _series(rows, field, width):
    """Read interval-end values and discard missing or ambiguous observations."""
    values = {}
    seen = set()
    if not isinstance(rows, list):
        return values
    for row in rows:
        try:
            start = datetime.fromisoformat(row["start"])
            end = datetime.fromisoformat(row["end"])
            if start.utcoffset() is None or end.utcoffset() is None:
                continue
            end_time = end.timestamp()
            if end_time % width or end_time - start.timestamp() != width:
                continue
            value = finite_number(row.get(field))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if end_time in seen:
            values.pop(end_time, None)
        elif value is not None:
            values[end_time] = value
        seen.add(end_time)
    return values


def _day(energy, weather, start, end, width, reference):
    if end <= start or start % width or end % width:
        return None
    try:
        total = 0.0
        previous = energy[start]
        for stamp in range(start + width, end + 1, width):
            present = energy[stamp]
            if present < previous:
                return None
            previous = present
            total += max(0.0, reference - weather[stamp])
    except KeyError:
        return None
    kwh = previous - energy[start]
    kd = total * (width / 86400)
    if not isfinite(kwh) or not isfinite(kd):
        return None
    return HeatingDay(kwh, kd, (end - start) / 86400)


def _fit(days):
    """Fit daily kWh to heating load, with a nonnegative weather slope."""
    average_load = sum(day.load for day in days) / len(days)
    average_energy = sum(day.daily_energy for day in days) / len(days)
    load_deltas = [day.load - average_load for day in days]
    variance = sum(delta * delta for delta in load_deltas)
    covariance = sum(
        delta * (day.daily_energy - average_energy)
        for delta, day in zip(load_deltas, days)
    )
    slope = max(0.0, covariance / variance) if variance else 0.0
    return average_energy - slope * average_load, slope


def _prediction(fit, day):
    intercept, slope = fit
    return max(0.0, intercept + slope * day.load)


def benchmark_metrics(
    energy_rows,
    weather_rows,
    *,
    boundaries: list[datetime],
    width: int,
    reference_c: float,
) -> Benchmark:
    """Compare seven completed days with disjoint prior days at similar weather.

    Heating-day eligibility is based on outdoor load. Meter readings cover the
    whole billed plant, including standby and any other modes. The comparison
    cannot account for changes in comfort, operating schedules, or occupancy.
    """
    values = {}
    attrs = {
        "comparison_start": boundaries[-MEASURED_DAYS - 1].date().isoformat(),
        "comparison_end": boundaries[-1].date().isoformat(),
        "baseline_start": boundaries[0].date().isoformat(),
        "baseline_end": boundaries[-MEASURED_DAYS - 1].date().isoformat(),
        "comparison_basis": "weather_normalized_prior_heating_days",
        "comparison_quality": "incomplete_measurement",
        "measured_days": 0,
        "baseline_days": 0,
        "statistics_period": "hour" if width == 3600 else "5minute",
    }
    result = Benchmark(values, attrs)
    reference = finite_number(reference_c)
    if reference is None:
        attrs["comparison_quality"] = "invalid_reference_temperature"
        return result
    attrs["reference_c"] = reference
    energy = _series(energy_rows, "sum", width)
    weather = _series(weather_rows, "mean", width)
    stamps = [int(boundary.timestamp()) for boundary in boundaries]
    days = [
        _day(energy, weather, start, end, width, reference)
        for start, end in zip(stamps, stamps[1:])
    ]
    measured = [day for day in days[-MEASURED_DAYS:] if day is not None]
    baseline = [
        day
        for day in days[:-MEASURED_DAYS]
        if day is not None and day.load >= MIN_HEATING_LOAD
    ]
    attrs.update(measured_days=len(measured), baseline_days=len(baseline))
    if len(measured) != MEASURED_DAYS:
        return result

    observed = sum(day.energy for day in measured)
    degree_days = sum(day.degree_days for day in measured)
    if not isfinite(observed) or not isfinite(degree_days):
        return result
    attrs.update(
        measured_energy_7d=round(observed, 3), degree_days_7d=round(degree_days, 3)
    )
    if degree_days > 0 and isfinite(intensity := observed / degree_days):
        values["intensity_7d"] = intensity

    if any(day.load < MIN_HEATING_LOAD for day in measured):
        attrs["comparison_quality"] = "outside_heating_weather"
        return result
    if len(baseline) < MIN_BASELINE_DAYS:
        attrs["comparison_quality"] = "insufficient_baseline"
        return result
    loads = [day.load for day in baseline]
    lower, upper = min(loads), max(loads)
    if upper - lower < MIN_BASELINE_LOAD_SPAN:
        attrs["comparison_quality"] = "insufficient_weather_variation"
        return result
    if any(
        not lower <= day.load <= upper
        or sum(abs(day.load - load) <= NEARBY_LOAD_TOLERANCE for load in loads)
        < MIN_NEARBY_DAYS
        for day in measured
    ):
        attrs["comparison_quality"] = "insufficient_weather_overlap"
        return result

    fitted = _fit(baseline)
    expected = sum(_prediction(fitted, day) * day.duration_days for day in measured)
    if not isfinite(expected) or expected <= 0 or fitted[1] <= 0:
        attrs["comparison_quality"] = "poor_baseline_fit"
        return result
    absolute_errors = [
        abs(day.daily_energy - _prediction(_fit(baseline[:i] + baseline[i + 1 :]), day))
        for i, day in enumerate(baseline)
    ]
    daily_error = sum(absolute_errors) / len(absolute_errors)
    # Scale the holdout-day MAE linearly. Day errors may be correlated, so the
    # resulting weekly error is a descriptive scale, not a confidence interval.
    weekly_error = daily_error * sum(day.duration_days for day in measured)
    if not isfinite(weekly_error):
        attrs["comparison_quality"] = "poor_baseline_fit"
        return result
    attrs.update(
        validation_error_kwh_per_day=round(daily_error, 3),
        validation_error_kwh_7d=round(weekly_error, 3),
    )
    if weekly_error > expected * MAX_VALIDATION_ERROR_FRACTION:
        attrs["comparison_quality"] = "poor_baseline_fit"
        return result

    difference = expected - observed
    savings = 100 * (difference / expected)
    if isfinite(savings):
        values.update(counterfactual_energy_7d=expected, savings_7d=savings)
        attrs.update(
            savings_kwh_7d=round(difference, 3),
            comparison_quality=(
                "within_validation_error"
                if abs(round(difference, 3)) <= round(weekly_error, 3)
                else "estimated"
            ),
        )
    else:
        attrs["comparison_quality"] = "poor_baseline_fit"
    return result
