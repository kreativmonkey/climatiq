"""Weather-matched plant comparisons using synthetic Recorder intervals."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.climatiq.benchmark import (
    benchmark_metrics,
    comparison_boundaries,
)


def history(end, measured_scale=1.0, noise=0.0, measured_load=10.0, width=3600):
    boundaries = comparison_boundaries(end)
    energy = []
    weather = []
    cumulative = 100.0

    def append(start, load):
        item = {
            "start": start.isoformat(),
            "end": (start + timedelta(seconds=width)).isoformat(),
        }
        energy.append({**item, "sum": cumulative})
        weather.append({**item, "mean": 22.0 - load})

    append(boundaries[0].astimezone(timezone.utc) - timedelta(seconds=width), 10)
    for i, (start, end) in enumerate(zip(boundaries, boundaries[1:])):
        start = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
        if i < 28:
            load = 6 + i % 7
            daily_kwh = 2 + 0.7 * load + noise * (-1) ** (i // 7)
        else:
            load = measured_load
            daily_kwh = (2 + 0.7 * load) * measured_scale
        while start < end:
            cumulative += daily_kwh * width / 86400
            append(start, load)
            start += timedelta(seconds=width)
    return (
        energy,
        weather,
        {"boundaries": boundaries, "width": width, "reference_c": 22},
    )


def end_at(year, month, day, zone="Europe/Berlin"):
    return datetime(year, month, day, tzinfo=ZoneInfo(zone))


@pytest.mark.parametrize(
    ("end", "elapsed_hours", "width"),
    [
        (end_at(2026, 3, 31), 167, 3600),
        (end_at(2026, 10, 28), 169, 3600),
        (end_at(2026, 1, 15, "Asia/Kolkata"), 168, 300),
    ],
)
@pytest.mark.parametrize("scale", [0.8, 1.15])
def test_exact_window_signed_comparison_and_timezone(end, elapsed_hours, width, scale):
    energy, weather, options = history(end, measured_scale=scale, width=width)
    result = benchmark_metrics(energy, weather, **options)
    expected = elapsed_hours * 9.0 / 24
    assert result.values["intensity_7d"] == pytest.approx(0.9 * scale)
    assert result.values["counterfactual_energy_7d"] == pytest.approx(expected)
    assert result.values["savings_7d"] == pytest.approx((1 - scale) * 100)
    assert result.attributes["savings_kwh_7d"] == round((1 - scale) * expected, 3)
    assert result.attributes["measured_energy_7d"] == round(expected * scale, 3)
    assert result.attributes["degree_days_7d"] == round(elapsed_hours * 10 / 24, 3)
    assert result.attributes["comparison_quality"] == "estimated"
    assert result.attributes["validation_error_kwh_7d"] == 0


@pytest.mark.parametrize("missing", ["energy", "weather", "reversal", "duplicated"])
def test_only_complete_measured_days_are_usable(missing):
    energy, weather, options = history(end_at(2026, 1, 15))
    if missing == "energy":
        energy.pop(-30)
    elif missing == "weather":
        weather[-30].pop("mean")
    elif missing == "reversal":
        energy[-30]["sum"] = 0
    else:
        weather.insert(-30, weather[-30].copy())
    result = benchmark_metrics(energy, weather, **options)
    assert result.values == {}
    assert result.attributes["measured_days"] == 6
    assert result.attributes["comparison_quality"] == "incomplete_measurement"


def test_insufficient_baseline_still_returns_measured_intensity():
    energy, weather, options = history(end_at(2026, 1, 15))
    result = benchmark_metrics(energy[-200:], weather[-200:], **options)
    assert result.values == {"intensity_7d": pytest.approx(0.9)}
    assert result.attributes["baseline_days"] == 1
    assert result.attributes["comparison_quality"] == "insufficient_baseline"


@pytest.mark.parametrize(
    ("load", "quality"),
    [(14, "insufficient_weather_overlap"), (2, "outside_heating_weather")],
)
def test_uncomparable_weather_does_not_produce_an_estimate(load, quality):
    energy, weather, options = history(end_at(2026, 1, 15), measured_load=load)
    result = benchmark_metrics(energy, weather, **options)
    assert result.values == {"intensity_7d": pytest.approx((2 + 0.7 * load) / load)}
    assert result.attributes["comparison_quality"] == quality


@pytest.mark.parametrize(
    ("noise", "quality"), [(0.8, "within_validation_error"), (5, "poor_baseline_fit")]
)
def test_holdout_error_is_reported_and_gates_comparison(noise, quality):
    energy, weather, options = history(
        end_at(2026, 1, 15), measured_scale=0.99, noise=noise
    )
    result = benchmark_metrics(energy, weather, **options)
    assert result.attributes["comparison_quality"] == quality
    assert result.attributes["validation_error_kwh_7d"] > noise * 7
    if quality == "within_validation_error":
        assert result.values["savings_7d"] == pytest.approx(1.0)
        assert result.attributes["savings_kwh_7d"] == 0.63
    else:
        assert "savings_7d" not in result.values
