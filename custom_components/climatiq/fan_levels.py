"""Conservative fan helpers; no HA imports, storage I/O or device writes."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
import re


def _percent(label):
    if not isinstance(label, str) or len(label) > 64:
        return None
    match = re.fullmatch(r"\s*([0-9]{1,3}(?:\.[0-9]{1,12})?)\s*%\s*", label)
    if match is None:
        return None
    value = Decimal(match[1])
    return value if 1 <= value <= 100 else None


def lowest_level(modes, floor, ceiling):
    """First unambiguous in-range percentage above a named quiet level."""
    levels = [
        (v, label)
        for label in modes
        if (v := _percent(label)) is not None and floor <= v <= ceiling
    ]
    if not levels:
        return None
    value, label = min(levels)
    return label if sum(v == value for v, _ in levels) == 1 else None


def next_level(modes, current, ceiling, floor=1):
    """Return the adjacent explicit percent label, preserving its spelling.

    ceiling is a finite numeric percentage (int/float, not bool). Current must
    exactly match a device label. Numeric aliases/duplicates at the current or
    next level are ambiguous: stop rather than skip them or infer a mapping.
    Auto, Silent, descriptive labels and bare numbers are never interpreted.
    """
    if (
        not isinstance(modes, Sequence)
        or isinstance(modes, (str, bytes))
        or type(ceiling) not in (int, float)
        or type(floor) not in (int, float)
        or not 1 <= floor <= ceiling <= 100
        or not math.isfinite(ceiling)
        or _percent(current) is None
    ):
        return None
    levels = {}
    for mode in modes:
        value = _percent(mode)
        if value is not None:
            levels.setdefault(value, []).append(mode)
    value = _percent(current)
    if value < floor or levels.get(value) != [current]:
        return None
    higher = sorted(level for level in levels if level > value)
    if not higher:
        return None
    target = higher[0]
    if target > Decimal(str(ceiling)) or len(levels[target]) != 1:
        return None
    return levels[target][0]


def quiet_feedback(entry, unit_id, now, *, records=None):
    """Block fan increases after too_loud/draft within the inclusive last 24h.

    unit_id is the climate entity ID, matching feedback['climate']. Feedback is
    NOT in ConfigEntry.data: caller supplies records asynchronously loaded from
    actions.history(hass, entry.entry_id) via comfort.load_records(), or the
    ComfortSensor.comfort_records cache when comfort_storage_valid is true.
    Missing/invalid history or unknown unit fails closed. No synchronous I/O.
    Confirmed and unconfirmed complaints both block; thermal votes never clear
    a complaint. Future, naive and malformed timestamps are not evidence.
    """
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("now must be timezone aware")
    now = now.astimezone(timezone.utc)
    data = getattr(entry, "data", None)
    units = data.get("units") if isinstance(data, Mapping) else None
    if (
        not isinstance(unit_id, str)
        or not isinstance(units, (list, tuple))
        or not any(
            isinstance(unit, Mapping) and unit.get("climate") == unit_id
            for unit in units
        )
        or not isinstance(records, (list, tuple))
        or any(not isinstance(record, Mapping) for record in records)
    ):
        return True
    for record in records:
        if record.get("climate") != unit_id or record.get("feedback") not in (
            "too_loud",
            "draft",
        ):
            continue
        raw = record.get("at")
        if not isinstance(raw, str):
            continue
        try:
            at = datetime.fromisoformat(raw)
            if at.utcoffset() is None:
                continue
            age = now - at.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            continue
        if timedelta(0) <= age <= timedelta(hours=24):
            return True
    return False
