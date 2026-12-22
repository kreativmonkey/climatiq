"""Read-only evidence for an additional *device* setpoint range, in Celsius.

Call learned_range separately for each indoor unit, using sorted fresh rows
[epoch_seconds, room_c, {mode: 'heat'|'off', setpoint_c: number, ...}]. No HA
objects, storage, clock, dependencies or control writes are used.

After 15 minutes at unchanged reported settings, require >=30 minutes and
seven readings, gaps <=360 seconds, room span <=0.3 K and drift <=0.2 K/hour.
Every temperature must be within 0.25 K of the user band. Each direction gets
one representative window per UTC day, >=6 hours apart, with >=3 days needed.
These are separated observations, not a causal proof of useful heat delivery.

The directional differences are setpoint-max_c (raise), min_c-setpoint
(reduce), or zero (within). High daily outliers are rejected with median/MAD;
the lower quartile is rounded DOWN to step_c (0.5 or 1), capped at 3 K.
margin_c is the largest supported directional result, NOT permission to use
it in an unobserved direction. The caller owns opt-in, current evidence,
hardware grid/limits, pauses and controller interlocks. User limits never move.

Optional metadata: outdoor_c, fan_mode, unit_id, min_c/max_c (historical band),
room_reported_at (fresh unique report, <=300 seconds old), hvac_action
('heating'), compressor_running (True), and paused/defrost/excluded/startup/
readback_failed (False). Provided invalid/contradictory values break a window.
Absent physical heating/report metadata is not inferred; this limitation is
explicit in evidence. samples counts readings in the retained independent
representative windows, not polling density or the number of repeated polls.
"""

from collections import Counter, defaultdict
from math import floor, isfinite
from statistics import linear_regression, median

SETTLE_S = 900
WINDOW_S = 1800
MAX_GAP_S = 360  # Allow a missed poll and jitter between five-minute bins.
MIN_DAYS = 3
SEPARATION_S = 21600


def _number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def learned_range(rows, min_c, max_c, step_c):
    """Return JSON-safe margin/evidence; None means no supported recommendation."""
    rejected = Counter()
    result = {
        "margin_c": None,
        "samples": 0,
        "status": "insufficient_evidence",
        "directional_margin_c": {"raise": None, "reduce": None},
        "evidence": {
            "required_days": MIN_DAYS,
            "settle_seconds": SETTLE_S,
            "window_seconds": WINDOW_S,
            "max_gap_seconds": MAX_GAP_S,
            "independent_windows": 0,
            "directions": {},
            "rejected": {},
            "limits": [
                "Observational, per indoor unit; no control permission or comfort-band change.",
                "Reported heat mode alone does not prove compressor operation or delivered heat.",
                "Without room_reported_at, row timestamps must represent fresh external room reports.",
                "Separated days may still share weather, solar and occupancy effects.",
                "Evidence in one direction does not establish safety in the other direction.",
            ],
        },
    }
    if not (
        _number(min_c)
        and _number(max_c)
        and -50 <= min_c < max_c <= 60
        and _number(step_c)
        and step_c in (0.5, 1)
    ):
        result["status"] = "invalid_config"
        return result
    if not isinstance(rows, list):
        result["status"] = "invalid_history"
        return result

    windows = defaultdict(list)
    settings = None
    since = None
    pending = []
    previous = None
    previous_row = None
    report_at = None
    report_value = None
    identity = None
    identity_seen = False

    def finish():
        if not pending or pending[-1][0] - pending[0][0] < WINDOW_S:
            return
        if len(pending) < 7:
            rejected["too_few_readings"] += 1
            return
        temperatures = [point[1] for point in pending]
        hours = [(point[0] - pending[0][0]) / 3600 for point in pending]
        if (
            max(temperatures) - min(temperatures) > 0.3 + 1e-9
            or abs(linear_regression(hours, temperatures).slope) > 0.2 + 1e-9
        ):
            rejected["unstable_room"] += 1
            return
        outside = [point[2].get("outdoor_c") for point in pending]
        if any(value is not None for value in outside) and (
            any(value is None for value in outside) or max(outside) - min(outside) > 2
        ):
            rejected["unstable_or_incomplete_outdoor"] += 1
            return
        target = pending[0][2]["setpoint_c"]
        direction, offset = (
            ("raise", target - max_c)
            if target > max_c
            else ("reduce", min_c - target)
            if target < min_c
            else ("within", 0.0)
        )
        windows[direction].append(
            {
                "at": pending[0][0],
                "end": pending[-1][0],
                "offset": offset,
                "points": len(pending),
                "outdoor": median(outside) if outside[0] is not None else None,
            }
        )

    for row in rows:
        if (
            not isinstance(row, (list, tuple))
            or len(row) != 3
            or not _number(row[0])
            or not 0 <= row[0] <= 1e12
        ):
            rejected["invalid_row"] += 1
            settings, since, pending, report_at = None, None, [], None
            continue
        at, temperature, data = row
        if previous is not None and at <= previous:
            if at == previous and row == previous_row:
                rejected["duplicate_row"] += 1
                continue
            result["status"] = "invalid_history"
            result["evidence"]["rejected"] = {"unordered_or_conflicting_timestamps": 1}
            return result
        gap = previous is not None and at - previous > MAX_GAP_S
        previous, previous_row = at, row
        valid = (
            _number(temperature)
            and -50 <= temperature <= 60
            and isinstance(data, dict)
            and data.get("mode") == "heat"
            and _number(data.get("setpoint_c"))
            and 16 <= data["setpoint_c"] <= 30
        )
        if valid:
            valid = (
                all(
                    data.get(key, False) is False
                    for key in (
                        "paused",
                        "defrost",
                        "excluded",
                        "startup",
                        "readback_failed",
                    )
                )
                and ("hvac_action" not in data or data["hvac_action"] == "heating")
                and (
                    "compressor_running" not in data
                    or data["compressor_running"] is True
                )
                and (
                    "outdoor_c" not in data
                    or (_number(data["outdoor_c"]) and -60 <= data["outdoor_c"] <= 60)
                )
                and ("fan_mode" not in data or isinstance(data["fan_mode"], str))
                and all(
                    key not in data or (_number(data[key]) and data[key] == expected)
                    for key, expected in (("min_c", min_c), ("max_c", max_c))
                )
            )
        if not valid or not min_c - 0.25 <= temperature <= max_c + 0.25:
            rejected["invalid_or_outside_band"] += 1
            settings, since, pending, report_at = None, None, [], None
            continue
        unit = data.get("unit_id")
        if (unit is not None and (not isinstance(unit, str) or not unit)) or (
            identity_seen and unit != identity
        ):
            result["status"] = "invalid_history"
            result["evidence"]["rejected"] = {"mixed_or_unknown_unit_identity": 1}
            return result
        identity, identity_seen = unit, True
        source_at = data.get("room_reported_at", at)
        signature = (data["setpoint_c"], data.get("fan_mode"))
        if (
            not _number(source_at)
            or not 0 <= at - source_at <= 300
            or (report_at is not None and source_at < report_at)
        ):
            rejected["stale_or_repeated_room_report"] += 1
            settings, since, pending = None, None, []
            continue
        if source_at == report_at:
            rejected["stale_or_repeated_room_report"] += 1
            if gap or settings != signature or temperature != report_value:
                settings, since, pending = signature, at, []
            continue
        report_gap = report_at is not None and source_at - report_at > MAX_GAP_S
        report_at, report_value = source_at, temperature
        if gap or report_gap or settings != signature:
            if gap:
                rejected["gap"] += 1
            settings, since, pending = signature, at, []
        if source_at - since < SETTLE_S:
            continue
        pending.append((source_at, temperature, data))
        if source_at - pending[0][0] >= WINDOW_S:
            finish()
            pending = []

    supported = []
    for direction, candidates in windows.items():
        days = defaultdict(list)
        for window in candidates:
            days[int(window["at"] // 86400)].append(window)
        independent = []
        for day in sorted(days):
            center = median(window["offset"] for window in days[day])
            representative = min(
                days[day],
                key=lambda window: (
                    abs(window["offset"] - center),
                    window["offset"],
                    window["at"],
                ),
            )
            if (
                not independent
                or representative["at"] - independent[-1]["end"] >= SEPARATION_S
            ):
                independent.append(representative)
        if independent:
            center = median(window["offset"] for window in independent)
            mad = median(abs(window["offset"] - center) for window in independent)
            kept = [
                window
                for window in independent
                if window["offset"] <= center + max(step_c, 3 * mad)
            ]
        else:
            kept = []
        offsets = sorted(window["offset"] for window in kept)
        margin = (
            min(3.0, floor((offsets[(len(offsets) - 1) // 4] + 1e-9) / step_c) * step_c)
            if len(kept) >= MIN_DAYS
            else None
        )
        evidence = {
            "candidate_windows": len(candidates),
            "independent_windows": len(kept),
            "rejected_high_outliers": len(independent) - len(kept),
            "margin_c": margin,
            "first_epoch": kept[0]["at"] if kept else None,
            "last_epoch": kept[-1]["end"] if kept else None,
            "outdoor_windows": sum(window["outdoor"] is not None for window in kept),
            "outdoor_range_c": [
                min(
                    window["outdoor"]
                    for window in kept
                    if window["outdoor"] is not None
                ),
                max(
                    window["outdoor"]
                    for window in kept
                    if window["outdoor"] is not None
                ),
            ]
            if any(window["outdoor"] is not None for window in kept)
            else None,
        }
        result["evidence"]["directions"][direction] = evidence
        result["evidence"]["independent_windows"] += len(kept)
        result["samples"] += sum(window["points"] for window in kept)
        if margin is not None:
            supported.append(margin)
            if direction in result["directional_margin_c"]:
                result["directional_margin_c"][direction] = margin
    if supported:
        result.update(margin_c=max(supported), status="supported_observation")
    result["evidence"]["rejected"] = dict(sorted(rejected.items()))
    return result
