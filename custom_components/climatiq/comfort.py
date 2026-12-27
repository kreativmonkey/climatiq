"""Local comfort preferences from confirmed reports."""

from datetime import timedelta
import math

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .readings import BUCKET_HOURS

THERMAL = {"too_cold": 1, "comfortable": 0, "too_warm": -1}
REQUIRED_DAYS = 3
LOOKBACK_DAYS = 60
MIN_C = 16.0
MAX_C = 28.0
MAX_SHIFT_C = 0.5
STEP_C = 0.5
MAX_RAISE_C = 1.5
MAX_REDUCTION_C = 1.0
WARM_DAYS = 4
DUPLICATE_WINDOW = timedelta(minutes=10)


def timestamp(value):
    if not isinstance(value, str):
        return None
    parsed = dt_util.parse_datetime(value)
    return parsed if parsed is not None and parsed.tzinfo else None


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


async def load_records(store):
    """Never replace an unexpected storage shape with an empty history."""
    records = await store.async_load()
    if records is None:
        return []
    if not isinstance(records, list) or any(
        not isinstance(item, dict) for item in records
    ):
        raise HomeAssistantError(
            "Invalid local feedback storage; refusing to overwrite"
        )
    return records


def _learn_band(result, days, low, high):
    """Replay daily votes, never counting the same complaint for two moves."""
    shift = 0.0
    recent = []
    review = None
    for day in sorted(days):
        _, vote, room = days[day]
        # If control already calls for that correction, the reading alone
        # says nothing about whether the threshold itself should move.
        if (vote == 1 and room < low + shift) or (vote == -1 and room > high + shift):
            vote = 0
        recent = [*recent[-3:], vote]
        if recent.count(1) >= REQUIRED_DAYS:
            direction = 1
        elif recent.count(-1) >= WARM_DAYS:
            direction = -1
        else:
            continue
        proposed = shift + direction * STEP_C
        if not (
            -MAX_REDUCTION_C <= proposed <= MAX_RAISE_C
            and MIN_C <= low + proposed < high + proposed <= MAX_C
        ):
            review = "upper" if direction > 0 else "lower"
        else:
            shift = proposed
            review = None
        recent.clear()
    if review:
        result["review_limit"] = review
    return {
        **result,
        "mode": "active",
        "status": "adapted"
        if shift
        else "collecting"
        if len(days) < REQUIRED_DAYS
        else "balanced",
        "max_shift_c": MAX_RAISE_C,
        "max_reduction_c": MAX_REDUCTION_C,
        "warm_required_days": WARM_DAYS,
        "effective_min_c": low + shift,
        "effective_max_c": high + shift,
        "shift_c": shift,
        "suggested_target_c": result["baseline_target_c"] + shift if shift else None,
    }


def suggestion(records, climate, low, high, now=None, *, active=False):
    """One latest confirmed thermal vote per local day and time bucket.

    Old reports, other bands and fan complaints cannot shift a suggested target.
    Observation keeps the original suggestion. Native control moves both limits together.
    """
    now = dt_util.as_local(now or dt_util.now())
    start_hour = now.hour // BUCKET_HOURS * BUCKET_HOURS
    result = {
        "mode": "observe_only",
        "status": "collecting",
        "days": 0,
        "required_days": REQUIRED_DAYS,
        "lookback_days": LOOKBACK_DAYS,
        "local_hours": f"{start_hour:02d}:00–{start_hour + BUCKET_HOURS:02d}:00",
        "min_limit_c": low if _finite(low) else None,
        "max_limit_c": high if _finite(high) else None,
        "max_shift_c": MAX_SHIFT_C,
        "baseline_target_c": None,
        "suggested_target_c": None,
        "shift_c": None,
    }
    if not (_finite(low) and _finite(high) and MIN_C <= low < high <= MAX_C):
        return {**result, "status": "unsupported_band"}
    middle = low + (high - low) / 2
    result["baseline_target_c"] = middle
    days = {}
    for record in records:
        at = timestamp(record.get("at"))
        kind = record.get("feedback")
        if (
            record.get("climate") != climate
            or record.get("confirmed") is not True
            or not isinstance(kind, str)
            or kind not in THERMAL
            or not _finite(record.get("room_c"))
            or not -50 <= record["room_c"] <= 60
            or not _finite(record.get("min_c"))
            or not _finite(record.get("max_c"))
            or record["min_c"] != low
            or record["max_c"] != high
            or at is None
            or not timedelta(0) <= now - at <= timedelta(days=LOOKBACK_DAYS)
        ):
            continue
        local = dt_util.as_local(at)
        if local.hour // BUCKET_HOURS != start_hour // BUCKET_HOURS:
            continue
        day = local.date()
        if day not in days or at >= days[day][0]:
            days[day] = (at, THERMAL[kind], record["room_c"])
    votes = [vote for _, vote, _ in days.values()]
    result["days"] = len(votes)
    if active:
        return _learn_band(result, days, low, high)
    if len(votes) < REQUIRED_DAYS:
        return result
    direction = next(
        (sign for sign in (-1, 1) if votes.count(sign) / len(votes) >= 0.75), 0
    )
    if not direction:
        return {
            **result,
            "status": "balanced",
            "suggested_target_c": middle,
            "shift_c": 0.0,
        }
    shift = min(MAX_SHIFT_C, STEP_C) * direction
    target = max(
        low,
        middle - MAX_SHIFT_C,
        min(high, middle + MAX_SHIFT_C, round(middle + shift, 3)),
    )
    return {
        **result,
        "status": "suggested",
        "shift_c": target - middle,
        "suggested_target_c": target,
    }
