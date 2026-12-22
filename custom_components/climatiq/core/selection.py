"""Choose at most one heating-head change from comparable local observations."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isfinite

HORIZON_HOURS = 0.5
ECONOMIC_HORIZON_HOURS = 2.0
UNKNOWN_OFF_RATE_K_PER_H = -0.6
MIN_EVIDENCE_MINUTES = 30.0
RESTART_MARGIN_K = 0.3
SAVING_RESERVE_K = 0.3
TRIAL_RESERVE_K = 0.6
LAST_HEAD_TRIAL_RESERVE_K = 1.0
MIN_SAVING_W = 20.0
MIN_SAVING_FRACTION = 0.05


@dataclass(frozen=True)
class Room:
    """Comfort bounds and recent K/hour drift for an indoor head."""

    now_c: float
    min_c: float
    max_c: float
    rate: float | None
    can_stop: bool
    can_restart: bool
    sensor: str
    needs_passive: bool = False


@dataclass(frozen=True)
class Stats:
    """Matched operating minutes, mean power, and K/hour drift by room."""

    minutes: float
    watts: float | None
    rates: tuple[float, ...]


def needs_recovery(current: float, lower: float, rate: float) -> bool:
    """A rising room can wait only if it reaches comfort within half an hour."""
    return current < lower and current + HORIZON_HOURS * rate < lower - 1e-9


def _projection(room: Room, rate: float | None) -> float:
    return room.now_c + HORIZON_HOURS * (0.0 if rate is None else rate)


def _rates(stats: Stats | None, count: int) -> tuple[float, ...] | None:
    if (
        stats is None
        or not isfinite(stats.minutes)
        or stats.minutes <= 0
        or len(stats.rates) != count
        or not all(isfinite(rate) for rate in stats.rates)
    ):
        return None
    return stats.rates


def _watts(stats: Stats | None) -> float | None:
    if (
        stats is None
        or not isfinite(stats.minutes)
        or stats.minutes < MIN_EVIDENCE_MINUTES
        or stats.watts is None
        or not isfinite(stats.watts)
        or stats.watts < 0
    ):
        return None
    return stats.watts


def _reserve(
    rooms: Sequence[Room],
    rates: tuple[float, ...],
    margin: float,
    *,
    hours: float = HORIZON_HOURS,
) -> float:
    return min(
        min(room.now_c, _projection(room, room.rate), room.now_c + hours * rate)
        - room.min_c
        - margin
        for room, rate in zip(rooms, rates, strict=True)
    )


def choose(
    rooms: Sequence[Room],
    current: int,
    history: Mapping[int, Stats],
    *,
    explore: bool,
) -> tuple[int, str] | None:
    """Return the head index and reason, with comfort taking priority over savings.

    History must already be matched to the current operating conditions. The
    caller owns actuator eligibility, observation windows, and trial throttling.
    """
    if not rooms or not 0 <= current < 1 << len(rooms):
        return None
    if any(
        not all(isfinite(value) for value in (room.now_c, room.min_c, room.max_c))
        or room.min_c >= room.max_c
        or (room.rate is not None and not isfinite(room.rate))
        for room in rooms
    ):
        return None

    measured_rates = tuple(room.rate or 0.0 for room in rooms)
    restarts = []
    overheats = []
    savings = []
    trials = []
    baseline = history.get(current)
    baseline_w = _watts(baseline)
    learned_baseline_rates = _rates(baseline, len(rooms))
    baseline_rates = learned_baseline_rates or measured_rates
    last_head = current.bit_count() == 1

    for index, room in enumerate(rooms):
        bit = 1 << index
        shared = [
            other for other in rooms if room.sensor and room.sensor == other.sensor
        ] or [room]
        if not current & bit:
            projected = _projection(room, room.rate)
            if (
                room.can_restart
                and room.now_c <= room.min_c + RESTART_MARGIN_K
                and (
                    needs_recovery(room.now_c, room.min_c, room.rate or 0.0)
                    or room.now_c >= room.min_c
                    and projected <= room.min_c
                )
                and all(other.now_c < other.max_c for other in shared)
            ):
                restarts.append((room.min_c - projected, -index))
            continue
        if not room.can_stop:
            continue

        candidate = history.get(current ^ bit)
        learned_rates = _rates(candidate, len(rooms))
        rates = measured_rates if learned_rates is None else learned_rates
        if (
            room.now_c > room.max_c
            and all(other.now_c > other.max_c for other in shared)
            and _reserve(rooms, rates, 0.0) >= 0
        ):
            overheats.append((room.now_c - room.max_c, -index))
            continue

        candidate_hours = (
            ECONOMIC_HORIZON_HOURS if learned_rates is not None else HORIZON_HOURS
        )
        if (
            baseline_w is None
            or baseline_w <= 0
            or any(other.rate is None for other in rooms)
            or any(
                max(
                    other.now_c,
                    _projection(other, other.rate),
                    other.now_c + candidate_hours * rate,
                )
                > other.max_c
                for other, rate in zip(rooms, rates, strict=True)
            )
        ):
            continue
        candidate_w = _watts(candidate)
        if candidate_w is not None:
            saving = baseline_w - candidate_w
            if (
                learned_rates is not None
                and saving >= max(MIN_SAVING_W, baseline_w * MIN_SAVING_FRACTION)
                and _reserve(rooms, rates, SAVING_RESERVE_K, hours=candidate_hours) >= 0
                and _reserve(rooms, baseline_rates, SAVING_RESERVE_K) >= 0
            ):
                savings.append((saving, -index))
            continue
        if explore:
            informative = room.needs_passive and not any(
                other_index != index
                and current & (1 << other_index)
                and room.sensor
                and room.sensor == other.sensor
                for other_index, other in enumerate(rooms)
            )
            if last_head and (not informative or learned_baseline_rates is None):
                continue
            margin = LAST_HEAD_TRIAL_RESERVE_K if last_head else TRIAL_RESERVE_K
            # A brief observed drop can rule out a trial. Require enough
            # positive evidence before relaxing the reserve for unknown cooling.
            reserve = min(
                _reserve(rooms, rates, margin, hours=candidate_hours),
                _reserve(rooms, baseline_rates, margin),
            )
            if (
                candidate is None
                or learned_rates is None
                or candidate.minutes < MIN_EVIDENCE_MINUTES
            ):
                prior_rates = (UNKNOWN_OFF_RATE_K_PER_H,) * len(rooms)
                reserve = min(reserve, _reserve(rooms, prior_rates, margin))
            if reserve >= 0:
                trials.append((reserve, informative, -index))

    for reason, ranked in (
        ("restart", restarts),
        ("overheat", overheats),
        ("saving", savings),
    ):
        if ranked:
            _, neg_index = max(ranked)
            return -neg_index, reason
    if trials:
        _, informative, neg_index = max(trials)
        return -neg_index, "thermal_trial" if informative else "trial"
    return None
