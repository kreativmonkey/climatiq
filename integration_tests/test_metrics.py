"""Pure accounting tests; no HA imports or recorder access."""

import copy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.climatiq.metrics import daily_metrics

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
YESTERDAY = datetime(2026, 12, 14, tzinfo=BERLIN)
MIDNIGHT = datetime(2026, 12, 15, tzinfo=BERLIN)
CUTOFF = MIDNIGHT + timedelta(hours=1)


def rows(begin, finish, field, value):
    begin, finish = begin.astimezone(UTC), finish.astimezone(UTC)
    result = []
    at = begin
    while at <= finish:
        result.append(
            {
                "start": (at - timedelta(minutes=5)).astimezone(BERLIN).isoformat(),
                "end": at.astimezone(BERLIN).isoformat(),
                field: value(at) if callable(value) else value,
            }
        )
        at += timedelta(minutes=5)
    return result


def calculate(energy=None, weather=None, **changes):
    args = dict(yesterday=YESTERDAY, midnight=MIDNIGHT, cutoff=CUTOFF, reference_c=20)
    args.update(changes)
    if energy is None:
        energy = rows(
            YESTERDAY,
            CUTOFF,
            "sum",
            lambda at: (at - YESTERDAY.astimezone(UTC)).total_seconds() / 3600,
        )
    if weather is None:
        weather = rows(YESTERDAY + timedelta(minutes=5), CUTOFF, "mean", 10)
    return daily_metrics(energy, weather, **args)


def test_complete_days_and_no_mutation():
    energy = rows(
        YESTERDAY,
        CUTOFF,
        "sum",
        lambda at: (at - YESTERDAY.astimezone(UTC)).total_seconds() / 3600,
    )
    weather = rows(YESTERDAY + timedelta(minutes=5), CUTOFF, "mean", 10)
    original = copy.deepcopy((energy, weather))
    assert calculate(energy, weather) == {
        "energy_today": 1.0,
        "energy_yesterday": 24.0,
        "degree_days_today": 0.417,
        "degree_days_yesterday": 10.0,
        "intensity_today": 2.4,
        "intensity_yesterday": 2.4,
    }
    assert (energy, weather) == original


@pytest.mark.parametrize(
    ("day", "hours"),
    [
        (datetime(2026, 3, 29, tzinfo=BERLIN), 23),
        (datetime(2026, 10, 25, tzinfo=BERLIN), 25),
    ],
)
def test_dst_calendar_day_uses_elapsed_utc(day, hours):
    today = day + timedelta(days=1)
    stop = today + timedelta(hours=1)
    energy = rows(
        day, stop, "sum", lambda at: (at - day.astimezone(UTC)).total_seconds() / 3600
    )
    weather = rows(day + timedelta(minutes=5), stop, "mean", 8)
    result = calculate(energy, weather, yesterday=day, midnight=today, cutoff=stop)
    assert result["energy_yesterday"] == hours
    assert result["degree_days_yesterday"] == hours / 2
    assert result["intensity_yesterday"] == 2


def test_exact_midnight_energy_endpoint_required():
    energy = rows(YESTERDAY + timedelta(minutes=5), CUTOFF, "sum", 10)
    result = calculate(energy)
    assert result["energy_yesterday"] is None
    assert result["energy_today"] == 0
    assert result["degree_days_yesterday"] == 10


@pytest.mark.parametrize("count", [1, 12, 13])
def test_internal_weather_gaps(count):
    weather = rows(YESTERDAY + timedelta(minutes=5), CUTOFF, "mean", 10)
    del weather[20 : 20 + count]
    result = calculate(weather=weather)
    assert result["degree_days_yesterday"] == (10 if count <= 12 else None)
    assert result["degree_days_today"] == 0.417


def test_linear_interpolation_temperatures_before_degree_clipping():
    stop = MIDNIGHT + timedelta(minutes=15)
    weather = rows(MIDNIGHT + timedelta(minutes=5), stop, "mean", 10)
    weather[0]["mean"], weather[-1]["mean"] = 18, 24
    weather[1]["mean"] = None
    result = calculate(weather=weather, cutoff=stop)
    assert result["degree_days_today"] == round(2 / 288, 3)


@pytest.mark.parametrize("remove", [0, -1])
def test_weather_boundaries_never_extrapolate(remove):
    weather = rows(MIDNIGHT + timedelta(minutes=5), CUTOFF, "mean", 10)
    del weather[remove]
    # Removing the newest bin selects the previous completed common endpoint.
    result = calculate(weather=weather)
    if remove == 0:
        assert result["degree_days_today"] is None
        assert result["energy_today"] == 1
    else:
        assert result["energy_today"] == 0.917
        assert result["degree_days_today"] == 0.382
        assert result["intensity_today"] == 2.4


def test_yesterday_missing_final_weather_bin_invalidates_only_weather():
    weather = rows(YESTERDAY + timedelta(minutes=5), CUTOFF, "mean", 10)
    weather = [row for row in weather if datetime.fromisoformat(row["end"]) != MIDNIGHT]
    result = calculate(weather=weather)
    assert result["degree_days_yesterday"] is None
    assert result["energy_yesterday"] == 24
    assert result["intensity_yesterday"] is None


@pytest.mark.parametrize("source", ["energy", "weather"])
def test_absent_or_stale_source_keeps_other_standalone(source):
    for absent in (True, False):
        old = (
            []
            if absent
            else rows(
                YESTERDAY,
                CUTOFF - timedelta(minutes=10),
                "sum" if source == "energy" else "mean",
                10,
            )
        )
        result = calculate(**{source: old})
        assert (
            result[f"{'energy' if source == 'energy' else 'degree_days'}_today"] is None
        )
        assert (
            result[f"{'degree_days' if source == 'energy' else 'energy'}_today"]
            is not None
        )
        assert result["intensity_today"] is None


def test_future_rows_do_not_extend_cutoff():
    weather = rows(
        YESTERDAY + timedelta(minutes=5), CUTOFF + timedelta(hours=1), "mean", 10
    )
    assert calculate(weather=weather)["energy_today"] == 1
    assert calculate(weather=weather)["degree_days_today"] == 0.417


def test_fresh_unaligned_sources_still_have_standalone_metrics():
    energy = rows(
        YESTERDAY,
        CUTOFF,
        "sum",
        lambda at: (at - YESTERDAY.astimezone(UTC)).total_seconds() / 3600,
    )
    energy = [
        row
        for row in energy
        if datetime.fromisoformat(row["end"]) != CUTOFF - timedelta(minutes=5)
    ]
    weather = rows(
        YESTERDAY + timedelta(minutes=5), CUTOFF - timedelta(minutes=5), "mean", 10
    )
    result = calculate(energy, weather)
    assert result["energy_today"] == 1
    assert result["degree_days_today"] == 0.382
    assert result["intensity_today"] is None


def test_negative_delta_and_zero_degree_days_have_no_ratio():
    energy = rows(
        YESTERDAY,
        CUTOFF,
        "sum",
        lambda at: -(at - YESTERDAY.astimezone(UTC)).total_seconds(),
    )
    assert calculate(energy)["energy_today"] is None
    result = calculate(
        weather=rows(YESTERDAY + timedelta(minutes=5), CUTOFF, "mean", 25)
    )
    assert result["degree_days_today"] == 0
    assert result["intensity_today"] is None


@pytest.mark.parametrize("bad", [None, "bad", float("nan"), float("inf"), True])
def test_bad_reference_only_invalidates_weather(bad):
    result = calculate(reference_c=bad)
    assert result["energy_today"] == 1
    assert result["degree_days_today"] is None


@pytest.mark.parametrize(
    "kind",
    [
        "unordered",
        "duplicate",
        "nonfinite",
        "naive",
        "malformed",
        "unaligned",
        "duration",
    ],
)
@pytest.mark.parametrize("source", ["energy", "weather"])
def test_bad_rows_are_safe_and_source_local(kind, source):
    field = "sum" if source == "energy" else "mean"
    data = rows(YESTERDAY, CUTOFF, field, 10)
    if kind == "unordered":
        data.reverse()
    elif kind == "duplicate":
        data.insert(1, dict(data[0]))
    elif kind == "nonfinite":
        data[1][field] = float("nan")
    elif kind == "naive":
        data[1]["end"] = "2026-12-14T00:05:00"
    elif kind == "malformed":
        data[1] = {}
    elif kind == "unaligned":
        data[1]["end"] = "2026-12-14T00:05:01+01:00"
    else:
        data[1]["start"] = data[1]["end"]
    result = calculate(**{source: data})
    assert result[f"{'energy' if source == 'energy' else 'degree_days'}_today"] is None
    assert (
        result[f"{'degree_days' if source == 'energy' else 'energy'}_today"] is not None
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"cutoff": CUTOFF + timedelta(seconds=1)},
        {"midnight": MIDNIGHT.replace(tzinfo=None)},
        {"yesterday": MIDNIGHT},
        {"cutoff": YESTERDAY},
        {"midnight": MIDNIGHT + timedelta(minutes=5)},
    ],
)
def test_bad_boundaries_return_empty_metrics(changes):
    assert all(value is None for value in calculate(**changes).values())


def test_no_completed_today_interval():
    result = calculate(cutoff=MIDNIGHT)
    assert result["energy_today"] is None
    assert result["degree_days_today"] is None
    assert result["energy_yesterday"] == 24


def test_both_missing():
    assert all(value is None for value in calculate([], []).values())
