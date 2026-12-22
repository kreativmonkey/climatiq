"""Exercise local, matched heating-combination observations."""

from copy import deepcopy
import json

import pytest

from custom_components.climatiq.core.selection_history import (
    History,
    MAX_AGE_SECONDS,
    MAX_BUCKETS,
    MAX_WINDOWS,
)


def window(history, data, start, key="matched", mask=3, watts=300):
    history.reset()
    for elapsed in range(0, 601, 30):
        assert history.observe(
            data,
            start + elapsed,
            key,
            mask,
            ("settings",),
            (20 + elapsed / 3600, 21 - elapsed / 1800),
            watts * elapsed / 300,
        ) is (elapsed == 600)


def test_integrates_power_and_room_temperature_rates():
    history = History()
    data = {}
    window(history, data, 1000)
    window(history, data, 1650, mask=1, watts=150)
    window(history, data, 2300, watts=500)
    restored = json.loads(json.dumps(data))
    stats = History().lookup(restored, 2900, "matched", 2)
    assert set(stats) == {1, 3}
    assert stats[3].minutes == 20
    assert stats[3].watts == pytest.approx(400)
    assert stats[3].rates == pytest.approx((1, -2))
    assert stats[1].minutes == 10
    assert stats[1].watts == pytest.approx(150)
    assert history.lookup(data, 2900, "other conditions", 2) == {}
    assert history.lookup(data, 2900, "matched", 3) == {}


@pytest.mark.parametrize(
    ("changed", "value"),
    [
        ("key", "changed"),
        ("mask", 1),
        ("signature", ("revised",)),
        ("now", 746),
        ("now", 500),
        ("temperatures", (20, float("nan"))),
        ("watts", float("inf")),
    ],
)
def test_discontinuities_drop_incomplete_window(changed, value):
    history = History()
    data = {}
    sample = {
        "key": "matched",
        "mask": 3,
        "signature": ("settings",),
        "temperatures": (20, 20),
        "watts": 100,
    }
    for now in range(100, 700, 30):
        assert not history.observe(data, now=now, **sample)
    final = dict(sample, now=700)
    final[changed] = value
    assert not history.observe(data, **final)
    assert data == {}


def test_reset_drops_partial_window_but_retains_evidence():
    history = History()
    data = {}
    window(history, data, 100)
    for now in range(730, 1300, 30):
        assert not history.observe(
            data, now, "matched", 3, ("settings",), (20, 21), 100
        )
    original = deepcopy(data)
    history.reset()
    assert not history.observe(data, 1300, "matched", 3, ("settings",), (20, 21), 100)
    assert data == original


def test_window_bucket_bounds_and_expiry():
    history = History()
    data = {}
    for index in range(MAX_WINDOWS + 1):
        window(history, data, 100 + 630 * index, watts=index)
    now = 100 + 630 * MAX_WINDOWS + 600
    stats = history.lookup(data, now, "matched", 2)[3]
    assert stats.minutes == 10 * MAX_WINDOWS
    assert stats.watts == pytest.approx((1 + MAX_WINDOWS) / 2)
    for index in range(MAX_BUCKETS):
        window(history, data, now + 30 + 630 * index, key=str(index))
    now += 630 * MAX_BUCKETS
    assert len(data["buckets"]) == MAX_BUCKETS
    assert history.lookup(data, now, "matched", 2) == {}
    assert history.lookup(data, now, str(MAX_BUCKETS - 1), 2)
    assert (
        history.lookup(data, now + MAX_AGE_SECONDS + 1, str(MAX_BUCKETS - 1), 2) == {}
    )


@pytest.mark.parametrize(
    "windows",
    [
        "invalid",
        [[1600, 600, 300, [1]]],
        [[1600, 600, float("nan"), [1, 2]]],
        [[1601, 600, 300, [1, 2]]],
        [[1600, 60, 300, [1, 2]]],
        [[1600, 600, -1, [1, 2]]],
        [[1599, 600, 300, [1, 2]], [1600, 600, 300, [1, 2]]],
    ],
)
def test_persisted_invalid_buckets_fail_closed(windows):
    history = History()
    data = {"buckets": [{"key": "matched", "mask": 3, "windows": windows}]}
    assert history.lookup(data, 1600, "matched", 2) == {}


def test_new_window_replaces_corrupted_store():
    history = History()
    data = {"buckets": "invalid"}
    window(history, data, 1630)
    assert history.lookup(data, 2230, "matched", 2)[3].minutes == 10


def test_regression_uses_interior_readings_with_noisy_endpoint():
    history = History()
    data = {}
    for elapsed in range(0, 601, 30):
        noise = 0.4 if elapsed == 600 else 0
        saved = history.observe(
            data, 100 + elapsed, "matched", 1, (), (20 + elapsed / 3600 + noise,), 100
        )
        assert saved is (elapsed == 600)
    rate = history.lookup(data, 700, "matched", 1)[1].rates[0]
    assert rate == pytest.approx(1.6233766234)


def test_temperature_polls_with_duplicate_reports_do_not_count_as_points():
    history = History()
    data = {}
    for elapsed in range(0, 601, 30):
        reported = elapsed // 75 * 75
        saved = history.observe(
            data,
            100 + elapsed,
            "matched",
            3,
            (),
            (20 + reported / 3600, 21),
            100,
            temperature_timestamps=(100 + reported, 100),
        )
        assert not saved
    assert data == {}


def test_irregular_gaps_through_75_seconds_and_identical_timestamp_poll():
    history = History()
    data = {}
    for elapsed in range(0, 601, 75):
        now = 100 + elapsed
        sample = (data, now, "matched", 1, (), (20 - elapsed / 3600,), 100)
        assert history.observe(*sample) is (elapsed == 600)
        assert not history.observe(*sample)
    assert history.lookup(data, 700, "matched", 1)[1].rates == pytest.approx((-1,))


def test_temperature_reports_before_window_start_are_excluded():
    history = History()
    data = {}
    for elapsed in range(0, 601, 30):
        reported = 70 if elapsed < 60 else 100 + elapsed
        temperature = 30 if elapsed < 60 else 20 - elapsed / 3600
        assert history.observe(
            data,
            100 + elapsed,
            "matched",
            1,
            (),
            (temperature,),
            100,
            temperature_timestamps=(reported,),
        ) is (elapsed == 600)
    assert history.lookup(data, 700, "matched", 1)[1].rates == pytest.approx((-1,))
