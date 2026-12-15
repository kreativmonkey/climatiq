"""Synthetic measured plant traces, including persistence and interrupted trials."""

import json

import pytest

from custom_components.climatiq.fan_trials import (
    abort,
    ready,
    restore,
    start,
    status,
    tick,
)

KEY = "opaque-pair-bin"


def baseline(seconds=18000, key=KEY, watts=1000, rate=0):
    state = {}
    for now in range(0, seconds + 1, 30):
        tick(state, now, key, 20 + rate * now / 900, watts, 5)
    return state, float(seconds)


def phase(state, now, power, gain=0, outdoor=5, seconds=900):
    room = state["last"]["point"][1]
    for offset in range(30, seconds + 1, 30):
        tick(state, now + offset, KEY, room + gain * offset / 900, power, outdoor)
    return now + seconds


def experiment(
    probe_watts=700, recovery_watts=1000, probe_gain=0, recovery_gain=0, base_rate=0
):
    state, now = baseline(rate=base_rate)
    assert ready(state, KEY, now)
    start(state, KEY, now)
    assert status(state, KEY)["phase"] == "probe"
    now = phase(state, now, probe_watts, probe_gain)
    assert status(state, KEY)["phase"] == "recovery"
    assert status(state, KEY)["return_required"]
    restore(state, now)
    assert not status(state, KEY)["return_required"]
    now = phase(state, now, recovery_watts, recovery_gain)
    return state, now


def test_baseline_and_budget_are_independent_requirements():
    state, now = baseline(900)
    assert status(state, KEY)["credit_s"] == 45
    assert not ready(state, KEY, now)
    with pytest.raises(ValueError):
        start(state, KEY, now)
    state, now = baseline()
    assert ready(state, KEY, now)
    assert not ready(state, "different", now)
    assert not ready(state, KEY, now + 76)
    start(state, KEY, now)
    assert status(state, KEY)["reserved_s"] == 900
    assert status(state, KEY)["credit_s"] == 0
    with pytest.raises(ValueError):
        start(state, KEY, now)


@pytest.mark.parametrize(
    "probe,recovery,gain,result",
    [
        (700, 1000, 0, "positive"),
        (1300, 1000, 0, "negative"),
        (1200, 1000, 0, "negative"),
        (900, 1000, 0, "positive"),
        (1000, 1000, 0, "inconclusive"),
        (1100, 1000, 0.10, "positive"),
        (1400, 1000, 0.20, "inconclusive"),
        (700, 1000, -0.10, "inconclusive"),
    ],
)
def test_flat_baseline_outcomes(probe, recovery, gain, result):
    state, now = experiment(probe, recovery, gain)
    report = status(state, KEY)
    assert report["phase"] == "idle"
    assert report["last_result"] == result
    assert report["spent_s"] == 900
    assert report["suitable_s"] == 19800
    assert report["credit_s"] == 90
    assert report["recent"][-1]["baseline_gain_c"] == 0
    assert not ready(state, KEY, now)
    assert json.loads(json.dumps(state, allow_nan=False)) == state


def test_warming_comparison_is_against_twice_baseline():
    state, _ = experiment(700, 1000, 0.2, 0.2, base_rate=0.2)
    assert status(state, KEY)["last_result"] == "positive"
    result = state["recent"][-1]
    assert result["baseline_gain_c"] == pytest.approx(0.2)
    assert result["probe_gain_c"] + result["recovery_gain_c"] == pytest.approx(0.4)


def test_measured_wh_and_full_recovery_determine_outcome():
    state, _ = experiment(500, 2000)
    report = state["recent"][-1]
    assert report["result"] == "negative"
    assert report["baseline_ws"] == 900000
    assert report["probe_ws"] == 457500
    assert report["recovery_ws"] == 1777500


@pytest.mark.parametrize("kind", ["gap", "key", "room", "outdoor", "ineligible", "nan"])
def test_interference_aborts_and_keeps_return_required(kind):
    state, now = baseline()
    start(state, KEY, now)
    now = phase(state, now, 700, seconds=60)
    args = [now + 30, KEY, 20, 700, 5]
    if kind == "gap":
        args[0] = now + 76
    elif kind == "key":
        args[1] = "other"
    elif kind == "room":
        args[2] = 21
    elif kind == "outdoor":
        args[4] = 7.1
    elif kind == "nan":
        args[3] = float("nan")
    else:
        args[1:] = [None] * 4
    tick(state, *args)
    report = status(state, KEY)
    assert report["phase"] == "idle"
    assert report["last_result"] == "aborted"
    assert report["return_required"]
    restore(state, args[0] + 30)
    assert not status(state, KEY)["return_required"]
    assert state["trial"] is None
    assert len(state["recent"]) == 1


def test_no_offline_credit_and_charged_overruns_until_restore():
    state, now = baseline()
    start(state, KEY, now)
    now = phase(state, now, 700)
    assert status(state, KEY)["credit_s"] == 45
    tick(state, now + 3600, None, None, None, None)
    assert state["spent_s"] == 4500
    assert state["suitable_s"] == 18900
    assert status(state, KEY)["credit_s"] < 0
    restore(state, now + 3660)
    assert state["spent_s"] == 4560
    assert state["reserved_s"] == 0
    assert not ready(state, KEY, now + 3660)


def test_probe_deadline_clips_energy_but_accounts_actual_elapsed():
    state, now = baseline()
    start(state, KEY, now)
    now = phase(state, now, 700, seconds=870)
    tick(state, now + 60, KEY, 20, 700, 5)
    assert state["trial"]["probe"]["seconds"] == 900
    assert state["spent_s"] == 930
    assert state["suitable_s"] == 18900
    assert status(state, KEY)["return_required"]
    restore(state, now + 60)
    assert status(state, KEY)["phase"] == "recovery"


def test_early_return_and_recovery_gap_are_aborted():
    state, now = baseline()
    start(state, KEY, now)
    restore(state, now + 30)
    assert status(state, KEY)["last_result"] == "aborted"
    assert not status(state, KEY)["return_required"]
    state, now = baseline()
    start(state, KEY, now)
    now = phase(state, now, 700)
    restore(state, now)
    tick(state, now + 76, KEY, 20, 1000, 5)
    assert status(state, KEY)["last_result"] == "aborted"
    assert not status(state, KEY)["return_required"]


def test_gradual_outdoor_drift_invalidates_trial():
    state, now = baseline()
    start(state, KEY, now)
    for n in range(1, 6):
        tick(state, now + n * 30, KEY, 20, 700, 5 + n * 0.5)
    assert status(state, KEY)["last_result"] == "aborted"
    assert state["recent"][-1]["reason"] == "outdoor_drift"


def test_persistence_mid_probe_does_not_reset_reservation_or_baseline():
    state, now = baseline()
    start(state, KEY, now)
    now = phase(state, now, 700, seconds=300)
    state = json.loads(json.dumps(state))
    now = phase(state, now, 700, seconds=600)
    restore(state, now)
    phase(state, now, 1000)
    assert status(state, KEY)["last_result"] == "positive"
    assert state["spent_s"] == 900


def test_flat_inconclusive_retry_requires_new_evidence_and_unknown_priority():
    state, now = experiment(1000, 1000)
    entry = state["evidence"][KEY]
    assert entry["retry_s"] == entry["suitable_s"] + 1800
    # Earn enough fresh budget and baseline without advancing wall time offline.
    for offset in range(30, 18001, 30):
        tick(state, now + offset, KEY, 20, 1000, 5)
    now += 18000
    assert ready(state, KEY, now)
    state["evidence"]["unknown"] = {
        "suitable_s": 900,
        "attempts": 0,
        "result": None,
        "retry_s": 0,
        "last_seen": now,
    }
    assert not ready(state, KEY, now)
    state["evidence"]["unknown"]["last_seen"] = now - 3601
    assert ready(state, KEY, now)
    start(state, KEY, now)
    abort(state, now + 30, "interference")
    assert (
        state["evidence"][KEY]["retry_s"] == state["evidence"][KEY]["suitable_s"] + 3600
    )


@pytest.mark.parametrize("power,result", [(700, "positive"), (1300, "negative")])
def test_known_results_are_not_retried_with_more_budget(power, result):
    state, now = experiment(power)
    for offset in range(30, 18001, 30):
        tick(state, now + offset, KEY, 20, 1000, 5)
    assert state["evidence"][KEY]["result"] == result
    assert state["suitable_s"] * 0.05 - state["spent_s"] >= 900
    assert not ready(state, KEY, now + 18000)


def test_clock_reversal_duplicates_and_offline_time_do_not_mint_credit():
    state, now = baseline(900)
    credit = status(state, KEY)["credit_s"]
    tick(state, now - 300, KEY, 20, 1000, 5)
    tick(state, now - 270, KEY, 20, 1000, 5)
    tick(state, now, KEY, 20, 1000, 5)
    tick(state, now, KEY, 20, 1000, 5)
    tick(state, now + 3600, KEY, 20, 1000, 5)
    assert status(state, KEY)["credit_s"] == credit
    tick(state, now + 3630, KEY, 20, 1000, 5)
    assert status(state, KEY)["credit_s"] == credit + 1.5


def test_recent_history_is_bounded_and_invalid_state_fails_closed():
    state, now = baseline()
    for i in range(15):
        state["evidence"][KEY]["result"] = None
        state["evidence"][KEY]["attempts"] = 0
        state["evidence"][KEY]["retry_s"] = 0
        if i:
            for offset in range(30, 18001, 30):
                tick(state, now + offset, KEY, 20, 1000, 5)
            now += 18000
        start(state, KEY, now)
        abort(state, now + 30, "x" * 100)
        restore(state, now + 30)
        now += 30
    assert len(state["recent"]) == 12
    assert len(state["recent"][-1]["reason"]) == 48
    assert len(state["baseline"]) <= 128
    state["spent_s"] = float("nan")
    with pytest.raises(ValueError):
        ready(state, KEY, now)


def test_exhausted_budget_stops_even_contiguous_overrun_and_retry_limit():
    state, now = baseline()
    start(state, KEY, now)
    now = phase(state, now, 700)
    tick(state, now + 30, KEY, 20, 700, 5)
    assert state["suitable_s"] == 18900
    assert status(state, KEY)["credit_s"] == 15
    tick(state, now + 60, KEY, 20, 700, 5)
    assert status(state, KEY)["phase"] == "idle"
    assert status(state, KEY)["return_required"]
    assert state["recent"][-1]["reason"] == "budget_exhausted"
    restore(state, now + 60)
    for offset in range(90, 18901, 30):
        tick(state, now + offset, KEY, 20, 1000, 5)
    state["evidence"][KEY]["attempts"] = 4
    assert not ready(state, KEY, now + 18900)


def test_separate_plants_no_shared_budget_and_key_capacity_fails_closed():
    state, now = baseline()
    other, _ = baseline(900)
    assert ready(state, KEY, now)
    assert not ready(other, KEY, 900)
    for index in range(63):
        tick(state, now + (index + 1) * 30, f"candidate-{index}", 20, 1000, 5)
    now += 63 * 30
    assert len(state["evidence"]) == 64
    for offset in range(30, 1801, 30):
        tick(state, now + offset, "overflow", 20, 1000, 5)
    assert len(state["evidence"]) == 64
    assert not ready(state, "overflow", now + 1800)
    assert KEY in state["evidence"]


def test_max_gap_counts_only_valid_intervals_and_zero_power_is_inconclusive():
    state = {}
    tick(state, 0, KEY, 20, 1000, 5)
    tick(state, 75, KEY, 20, 1000, 5)
    assert state["suitable_s"] == 75
    tick(state, 151, KEY, 20, 1000, 5)
    assert state["suitable_s"] == 75
    state, now = baseline(watts=0)
    start(state, KEY, now)
    now = phase(state, now, 0)
    restore(state, now)
    phase(state, now, 0)
    assert status(state, KEY)["last_result"] == "inconclusive"
