"""Shared-probe recovery events use only data available on return."""

import json
from math import log

import pytest

from custom_components.climatiq.core import recovery_score as score


def sample(
    state, ts, reason, room=19, target=20, confidence=1, reported=None, fresh=True
):
    units = [
        dict(
            entity=e,
            temperature="room",
            room_c=room,
            reported_ts=ts if reported is None else reported,
            **({} if fresh is None else {"fresh": fresh}),
            mode="heat" if e == "a" else "off",
        )
        for e in ("a", "b")
    ]
    result = [
        dict(
            entity=e,
            occupancy_plan=dict(reason=reason, home_min_c=low),
            building_model=dict(loss_per_h=0.1, recovery_k_h=4, confidence=confidence),
        )
        for e, low in (("a", target - 0.5), ("b", target))
    ]
    score.observe(state, dict(units=units, ts=ts, outdoor_c=0), result)
    return score.summary(state)


@pytest.mark.parametrize("reason", ["home", "recover_now"])
def test_scheduled_and_early_recovery_use_shared_home_minimum(reason):
    state = {}
    sample(state, 0, "scheduled_setback")
    forecast = sample(state, 60, reason)
    assert forecast["pending"] == 1 and forecast["samples"] == 0
    expected = 600 * log(21 / 20)
    assert forecast["zones"]["room"]["pending"]["forecast_minutes"] == pytest.approx(
        expected
    )
    assert sample(state, 660, reason, 19.6, confidence=0.5)["samples"] == 0
    report = sample(state, 1290, "home", 20, reported=1260)
    assert report["samples"] == 1 and report["pending"] == 0
    assert report["bias"] == report["mae"] == pytest.approx(expected - 20)
    assert report["zones"]["room"]["last"]["actual_minutes"] == 20
    assert sample(state, 1350, "home", 21)["samples"] == 1
    score.interrupt(state)
    assert score.summary(json.loads(json.dumps(state))) == report


@pytest.mark.parametrize(
    "event",
    ["stale", "cold_start", "limits", "gap", "restart", "normal_home", "new_trip"],
)
def test_no_fabricated_recovery(event):
    state = {}
    sample(state, 0, "home" if event == "normal_home" else "limited_setback")
    sample(state, 60, "home", confidence=0.1 if event == "cold_start" else 1)
    if event == "restart":
        score.interrupt(state)
    if event == "new_trip":
        sample(state, 120, "scheduled_setback")
    result = sample(
        state,
        1500 if event == "gap" else 180,
        "home",
        21,
        target=21 if event == "limits" else 20,
        reported=-1000 if event == "stale" else None,
    )
    assert result["samples"] == 0 and result["mae"] is None


@pytest.mark.parametrize("fresh", [True, False])
def test_recovery_start_uses_the_learned_freshness_not_300_s(fresh):
    """A 600 s sensor's report aged 450 s is fresh; HA's flag decides."""
    state = {}
    sample(state, 0, "scheduled_setback")
    result = sample(state, 500, "home", reported=50, fresh=fresh)
    assert result["pending"] == (1 if fresh else 0)


def test_recovery_start_without_the_flag_keeps_a_bounded_age():
    for reported, pending in ((50, 0), (450, 1)):
        state = {}
        sample(state, 0, "scheduled_setback")
        result = sample(state, 500, "home", reported=reported, fresh=None)
        assert result["pending"] == pending
