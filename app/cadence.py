"""Report timing relative to each room sensor's cadence; mirrors HA's cadence.py.

HA sends the learned typical interval as report_interval_s. Without it (an
older integration), the lowest interval that occurs at least twice among the
unit's own reports is used; gaps under 10 s (resends) never count. Factors and rationale:

* gap <= 2.5 T inside a run: jitter and one missed report (2 T) pass, two
  missed reports in a row (3 T) do not. 1.5 T only bounds the interval cluster.
* fresh <= 2.5 T, one missed report (at least 60 s, the HA poll granularity).
* evidence needs two contiguous intervals and, where a minimum observation
  time is physically required, that duration up to 10 % of one interval.
* silence="plausible" (HA judged a quiet on_change sensor unchanged): HA adds
  the last value at age 0; the newest gap counts as contiguous and the trend
  window extends by its length.
Unknown T: fresh up to 300 s (the previous behaviour) and no trend.
"""

from statistics import median

GAP = 1.5
MISSED = 2.5
FRESH = MISSED
TREND_INTERVALS = 2
JITTER = 0.1
MIN_FRESH_S = 60
MIN_GAP_S = 10
BOOTSTRAP_FRESH_S = 300
MAX_INTERVAL_S = 30 * 60
TREND_SPAN_S = 300
TREND_WINDOW_S = 600
STALL_SPAN_S = 600


def valid(interval):
    return type(interval) in (int, float) and 0 < interval <= MAX_INTERVAL_S


def interval(provided, ages):
    """Ages are relative seconds, newest last or in any order."""
    if valid(provided):
        return provided
    ordered = sorted(ages)
    gaps = sorted(
        b - a
        for a, b in zip(ordered, ordered[1:])
        if MIN_GAP_S <= b - a <= MAX_INTERVAL_S
    )
    for low in gaps:
        cluster = [gap for gap in gaps if low <= gap <= GAP * low]
        if len(cluster) >= 2:
            return median(cluster)
    return None


def fresh_s(interval):
    if not valid(interval):
        return BOOTSTRAP_FRESH_S
    return min(MAX_INTERVAL_S, max(MIN_FRESH_S, FRESH * interval))


def window_s(interval):
    if not valid(interval):
        return TREND_WINDOW_S
    span = (TREND_INTERVALS - 1) * GAP * interval + MISSED * interval
    return max(TREND_WINDOW_S, span)


def covered(span, intervals, interval, minimum_s=0):
    return intervals >= TREND_INTERVALS and span >= minimum_s - JITTER * interval


def bridge(ages, silence):
    """Length of a plausible silent gap ending at the newest sample, else 0."""
    if silence != "plausible" or len(ages) < 2:
        return 0
    return ages[-2] - ages[-1]


def run(ages, interval, bridged=False):
    """Indices of contiguous reports, newest first; ages sorted descending."""
    if not ages or not valid(interval):
        return []
    indices = [len(ages) - 1]
    for i in reversed(range(len(ages) - 1)):
        gap = ages[i] - ages[indices[-1]]
        if not 0 < gap or (
            gap > MISSED * interval and not (bridged and len(indices) == 1)
        ):
            break
        indices.append(i)
    return indices
