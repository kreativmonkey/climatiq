"""Forecast metered plant power on the UTC quarter hours used by energy planners."""

from collections import defaultdict
from datetime import UTC, datetime
import logging
import math
from statistics import median

QUARTER = 900
HORIZON = 48 * 4
HISTORY_SECONDS = 14 * 86400
MAX_SAMPLE_GAP = 600
_LOGGER = logging.getLogger(__name__)


def _watts(value):
    return type(value) in (float, int) and 0 <= value <= 100_000


def _timestamp(value):
    # Bound timestamps before converting to local wall time for the profile.
    return type(value) in (float, int) and 0 <= value < 4_102_444_800


def observe_power(state, frame):
    """Integrate one plant meter, including standby. Break intervals across gaps."""
    now = frame.get("ts")
    if not _timestamp(now):
        return
    watts = frame.get("power_w") if frame.get("power_fresh", True) else None
    previous = state.get("sample")
    if previous and now < previous[0]:
        return
    state["sample"] = [now, watts if _watts(watts) else None]
    if (
        not _watts(watts)
        or not previous
        or not _watts(previous[1])
        or not 0 < now - previous[0] <= MAX_SAMPLE_GAP
    ):
        return
    history = state.setdefault("quarters", {})
    start, previous_w = previous
    while start < now:
        boundary = int(start // QUARTER) * QUARTER
        end = min(boundary + QUARTER, now)
        seconds = end - start
        bucket = history.setdefault(str(boundary), [0, 0])
        bucket[0] += previous_w * seconds
        bucket[1] += seconds
        start = end
    if state.get("trim_day") != now // 86400:
        state["trim_day"] = int(now // 86400)
        state["quarters"] = {
            key: value
            for key, value in history.items()
            if int(key) >= now - HISTORY_SECONDS
        }


def recorder_quarters(hass, entity, now):
    """Read completed quarters in Recorder's executor. Request statistics in W."""
    from homeassistant.components.recorder.history import get_significant_states
    from homeassistant.components.recorder.statistics import statistics_during_period

    end = int(now // QUARTER) * QUARTER
    start = end - HISTORY_SECONDS
    since = datetime.fromtimestamp(start, UTC)
    rows = statistics_during_period(
        hass,
        since,
        datetime.fromtimestamp(end, UTC),
        {entity},
        "5minute",
        {"power": "W"},
        {"mean"},
    ).get(entity, [])
    buckets = {}
    first = end
    for row in rows:
        t = row["start"]
        watts = row.get("mean")
        if not (
            start <= t < end
            and t % 300 == 0
            and row["end"] == t + 300
            and _watts(watts)
        ):
            continue
        first = min(first, t)
        key = str(int(t // QUARTER) * QUARTER)
        bucket = buckets.setdefault(key, [0, 0])
        bucket[0] += watts * 300
        bucket[1] += 300
    # Raw meter events can be much more frequent than five-minute statistics.
    raw_start = end - 3 * 86400
    if first > raw_start:
        states = get_significant_states(
            hass,
            datetime.fromtimestamp(raw_start, UTC),
            datetime.fromtimestamp(first, UTC),
            [entity],
            include_start_time_state=False,
            significant_changes_only=False,
        )
        history = {}
        for state in states.get(entity, []):
            unit = state.attributes.get("unit_of_measurement")
            try:
                watts = float(state.state) * {"W": 1, "kW": 1000}[unit]
            except (KeyError, ValueError, TypeError):
                watts = None
            observe_power(
                history, {"ts": state.last_updated.timestamp(), "power_w": watts}
            )
        for key, (energy, seconds) in history.get("quarters", {}).items():
            bucket = buckets.setdefault(key, [0, 0])
            bucket[0] += energy
            bucket[1] += seconds
    return buckets


def recorder_means(hass, entity, start, end):
    """Five-minute meter means as (start, watts), in Recorder's executor."""
    from homeassistant.components.recorder.statistics import statistics_during_period

    rows = statistics_during_period(
        hass,
        datetime.fromtimestamp(start, UTC),
        datetime.fromtimestamp(end, UTC),
        {entity},
        "5minute",
        {"power": "W"},
        {"mean"},
    ).get(entity, [])
    return [(r["start"], r["mean"]) for r in rows if _watts(r.get("mean"))]


def merge_quarters(history, buckets):
    """Keep live and restored samples, including partially covered quarters."""
    if not buckets:
        return 0
    quarters = history.setdefault("quarters", {})
    before = len(quarters)
    for key, bucket in buckets.items():
        quarters.setdefault(key, bucket)
    return len(quarters) - before


def _local_quarter(stamp, zone):
    local = datetime.fromtimestamp(stamp, zone)
    return local.date(), local.hour * 4 + local.minute // 15


def _profile(state, start, zone):
    daily = defaultdict(dict)
    for key, (watt_seconds, seconds) in state.get("quarters", {}).items():
        stamp = int(key)
        if (
            start - HISTORY_SECONDS <= stamp < start
            and 0.75 * QUARTER <= seconds <= QUARTER
        ):
            watts = watt_seconds / seconds
            if _watts(watts):
                day, quarter = _local_quarter(stamp, zone)
                # During the autumn clock change both occurrences count as one day.
                daily[quarter].setdefault(day, []).append(watts)
    profile = {}
    for quarter, by_date in daily.items():
        if len(by_date) < 2:
            continue
        values = {day: median(readings) for day, readings in by_date.items()}
        for weekend in (False, True):
            same_day_type = [
                value
                for day, value in values.items()
                if (day.weekday() >= 5) == weekend
            ]
            profile[weekend, quarter] = median(
                same_day_type if len(same_day_type) >= 2 else values.values()
            )
    return profile


def forecast(state, frame, plan, slots, zone):
    """Publish mean W for the remaining current quarter and each following full quarter."""
    # Validate before integration as well as profile lookup. The next meter
    # sample may still belong to a damaged bucket restored from storage.
    sample = state.get("sample")
    if "sample" in state and not (
        isinstance(sample, list)
        and len(sample) == 2
        and _timestamp(sample[0])
        and (sample[1] is None or _watts(sample[1]))
    ):
        del state["sample"]
        _LOGGER.warning("Skipping malformed MPC meter sample")
    if "trim_day" in state and not (
        type(state["trim_day"]) is int and _timestamp(state["trim_day"] * 86400)
    ):
        del state["trim_day"]
        _LOGGER.warning("Resetting invalid MPC trim_day")
    if "quarters" in state and not isinstance(state["quarters"], dict):
        del state["quarters"]
        _LOGGER.warning("Resetting invalid MPC quarters container")
    quarters = state.get("quarters", {})
    for key, bucket in list(quarters.items()):
        if not (
            isinstance(key, str)
            and key.isdecimal()
            and len(key) <= 10
            and _timestamp(int(key))
            and isinstance(bucket, list)
            and len(bucket) == 2
            and type(bucket[1]) in (int, float)
            and 0 < bucket[1] <= QUARTER
            and type(bucket[0]) in (int, float)
            and _watts(bucket[0] / bucket[1])
        ):
            del quarters[key]
            _LOGGER.warning("Skipping malformed MPC meter quarter %r", key)
    observe_power(state, frame)
    now = frame.get("ts")
    measured = frame.get("power_w")
    if not _timestamp(now) or now < state["sample"][0]:
        return {}
    start = int(now // QUARTER) * QUARTER
    profile = _profile(state, start, zone)
    planned = plan.get("power_w") or []
    # MPC intervals start at observation time. The consumer's intervals start
    # on the wall clock, so a single quarter can overlap two MPC intervals.
    power, sources = [], []
    for i in range(HORIZON):
        quarter = start + i * QUARTER
        left, right = max(quarter, now), quarter + QUARTER
        day, local_quarter = _local_quarter(quarter, zone)
        historical = profile.get((day.weekday() >= 5, local_quarter))
        elapsed = left
        watt_seconds = 0
        used = set()
        while elapsed < right:
            j = math.floor((elapsed - now) / QUARTER)
            end = min(right, now + (j + 1) * QUARTER)
            if j < len(planned) and _watts(planned[j]):
                watts, source = planned[j], "mpc"
            elif historical is not None:
                watts, source = historical, "profile"
            elif i == 0 and frame.get("power_fresh", True) and _watts(measured):
                watts, source = measured, "persistence"
            else:
                used.clear()
                break
            watt_seconds += watts * (end - elapsed)
            used.add(source)
            elapsed = end
        power.append(round(watt_seconds / (right - left), 1) if used else None)
        sources.append("+".join(sorted(used)) if used else None)
    if power[0] is None:
        return {}
    return {
        "generated_at": datetime.fromtimestamp(now, UTC).isoformat(),
        "start": datetime.fromtimestamp(start, UTC).isoformat(),
        "interval_minutes": 15,
        "power_w": power,
        "sources": sources,
    }
