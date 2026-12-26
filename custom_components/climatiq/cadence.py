"""Report timing derived from each room sensor's own cadence; standard library only.

ClimatIQ never assumes a fixed report period. Every room thermometer has a
typical interval T (learned by QualityTracker, seeded from Recorder, or, for a
profile without one, the shortest interval among its own real reports). All
report-timing checks are relative to T:

* gap: 1.5 T separates jitter (293 s, 300.1 s on a nominal 300 s) from a
  missing report; it also bounds the interval cluster.
* run: consecutive reports belong together while apart <= 2.5 T, so one
  missed report (2 T, with jitter) is forgiven; two in a row (3 T) are not.
* fresh: the newest report counts as current while <= 2.5 T old (one missed
  report), with a 60 s floor because the coordinator polls every 30 s.
* trend: needs two contiguous intervals (three reports) and, where a minimum
  observation time is physically required, that duration up to 10 % of one
  interval of report jitter.
* silent: three missed reports (> 3 T, at least 180 s) raise the
  not-reporting repair.
* gaps under 10 s (resends, attribute-only rows) never define a cadence.

Plausible silence (quality.judge_silence) bridges the gap since the last real
report: the coordinator appends the last value at age 0 and marks the profile
with silence="plausible"; that newest gap is then contiguous and the trend
window extends by its length (zero change inferred from no report).

Unknown T keeps the previous conservative behaviour: fresh up to 300 s and no
trend. Learning converges within a few reports, so this never persists.
"""

from statistics import median

GAP = 1.5
# One missed report (2 T) plus jitter; two missed reports (3 T) do not pass.
MISSED = 2.5
FRESH = MISSED
SILENT = 3
TREND_INTERVALS = 2
JITTER = 0.1
MIN_FRESH_S = 60
MIN_GAP_S = 10
PHASE_TOLERANCE = 0.1
# A Recorder cadence must explain a real share of the history, so a few
# startup reads or bursts after restarts cannot define it.
MIN_CLUSTER_SHARE = 0.1
BOOTSTRAP_FRESH_S = 300
# Plausibility bound for a learned interval; also the last-known horizon.
MAX_INTERVAL_S = 30 * 60
# Report history kept for the pattern; on_change sensors may be quiet for hours.
PATTERN_MAX_S = 6 * 3600
# Physical minimum observation times, independent of the sensor.
TREND_SPAN_S = 300
STALL_SPAN_S = 600  # a fan assist needs about ten minutes without warming
TREND_WINDOW_S = 600


def valid(interval):
    return type(interval) in (int, float) and 0 < interval <= MAX_INTERVAL_S


def _gaps(stamps):
    ordered = sorted(stamps)
    return sorted(b - a for a, b in zip(ordered, ordered[1:]) if MIN_GAP_S <= b - a)


def _cluster(gaps, members, share=0):
    """Median of the lowest cluster [m, 1.5 m] with enough members.

    share additionally requires that fraction of all gaps in the cluster.
    """
    gaps = sorted(gap for gap in gaps if MIN_GAP_S <= gap <= MAX_INTERVAL_S)
    needed = max(members, share * len(gaps))
    for low in gaps:
        cluster = [gap for gap in gaps if low <= gap <= GAP * low]
        if len(cluster) >= needed:
            return median(cluster)
    return None


def from_samples(samples):
    """Lowest repeated interval among real reports (at least two alike)."""
    return _cluster(_gaps(age for age, _ in samples), 2)


def interval(profile):
    value = profile.get("report_interval_s")
    return value if valid(value) else from_samples(profile.get("samples") or [])


def fresh_s(interval):
    if not valid(interval):
        return BOOTSTRAP_FRESH_S
    return min(MAX_INTERVAL_S, max(MIN_FRESH_S, FRESH * interval))


def gap_s(interval):
    return GAP * interval


def run_gap_s(interval):
    """Largest gap inside a run: one missed report is forgiven."""
    return MISSED * interval


def silent_s(interval):
    if not valid(interval):
        return None
    return max(SILENT * MIN_FRESH_S, min(MAX_INTERVAL_S, SILENT * interval))


def window_s(interval):
    """Trend lookback: the physical window, or two intervals for slow sensors
    (one of them may span a missed report)."""
    return max(
        TREND_WINDOW_S,
        (TREND_INTERVALS - 1) * gap_s(interval) + run_gap_s(interval),
    )


def bridge_s(profile):
    """Length of a plausible silent gap ending at the newest sample, else 0."""
    samples = profile.get("samples") or []
    if profile.get("silence") != "plausible" or len(samples) < 2:
        return 0
    return samples[-2][0] - samples[-1][0]


def window(profile):
    return window_s(interval(profile) or 0) + bridge_s(profile)


def fresh(profile):
    samples = profile.get("samples") or []
    return bool(samples) and 0 <= samples[-1][0] <= fresh_s(interval(profile))


def covered(span, intervals, interval, minimum_s=0):
    """Enough contiguous evidence for a trend or a persistent deviation."""
    return intervals >= TREND_INTERVALS and span >= minimum_s - JITTER * interval


def run(samples, interval, bridged=False):
    """Newest-first contiguous reports; stop at the first gap > 2.5 T.

    bridged accepts the newest gap: a plausible silence with zero change.
    """
    if not samples or not valid(interval):
        return []
    points = [tuple(samples[-1])]
    for age, value in reversed(samples[:-1]):
        gap = age - points[-1][0]
        if not 0 < gap or (
            gap > run_gap_s(interval) and not (bridged and len(points) == 1)
        ):
            break
        points.append((age, value))
    return points


def estimate(stamps):
    """Typical interval from Recorder rows (state changes only).

    Unchanged reports are not stored, so rows are k*T apart. Return the median
    of the smallest cluster [m, 1.5 m] with at least three members and 10 % of
    all gaps; isolated bursts, resends or attribute-only rows (< 10 s) cannot
    define the cadence.
    """
    return _cluster(_gaps(stamps), 3, MIN_CLUSTER_SHARE)


def _number(state):
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return value if value == value and abs(value) != float("inf") else None


def report_segments(rows):
    """Split Recorder rows [(stamp, state), ...] into runs of real reports.

    A row that is not a number (unavailable, unknown after an HA or sensor
    restart) ends a run, and the first value after it is dropped: it is the
    restored or initially read value at an arbitrary phase, not a report on
    the sensor's own schedule. Gaps are only measured inside a run.
    """
    segments, current, broken = [], [], False
    for stamp, state in sorted(rows, key=lambda row: row[0]):
        if _number(state) is None:
            if current:
                segments.append(current)
            current, broken = [], True
        elif broken:
            broken = False
        else:
            current.append(stamp)
    if current:
        segments.append(current)
    return segments


def recorder_profile(stamps):
    """(interval, pattern, longest_gap) seed from Recorder change rows.

    stamps is one list of change times or a list of runs from
    report_segments; gaps never span two runs.

    longest_gap (capped at 6 h) bounds plausible silence right after a restart,
    before live history exists.

    Rows spanning unchanged time (gap > 1.5 T) reveal the pattern: a fixed
    sensor only reports on its grid, so those gaps are near multiples of T; an
    on_change sensor's quiet gaps are arbitrary. Too few such gaps: unknown.
    For on_change sensors T is the cadence while the value changes (a ramp);
    the silence judgement, not T, decides about their quiet periods.
    """
    runs = stamps if stamps and isinstance(stamps[0], (list, tuple)) else [stamps]
    gaps = sorted(gap for run in runs for gap in _gaps(run))
    interval = _cluster(gaps, 3, MIN_CLUSTER_SHARE)
    if interval is None:
        return None, "unknown", None
    longest = min(PATTERN_MAX_S, max(gaps)) if gaps else None
    long = [gap for gap in gaps if gap > GAP * interval]
    if len(long) < 3:
        return interval, "unknown", longest
    locked = sum(
        abs(gap - round(gap / interval) * interval) <= PHASE_TOLERANCE * interval
        for gap in long
    )
    pattern = "fixed" if locked >= 0.8 * len(long) else "on_change"
    return interval, pattern, longest
