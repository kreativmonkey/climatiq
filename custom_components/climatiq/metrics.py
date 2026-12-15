"""Pure five-minute installation accounting, using UTC elapsed intervals."""

import math
from datetime import datetime, timezone

BIN = 300
NAMES = (
    "energy_today",
    "energy_yesterday",
    "degree_days_today",
    "degree_days_yesterday",
    "intensity_today",
    "intensity_yesterday",
)


def _number(value):
    if type(value) not in (int, float):
        raise ValueError
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def _stamp(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError
    stamp = value.astimezone(timezone.utc).timestamp()
    if stamp % BIN:
        raise ValueError
    return int(stamp)


def _rows(rows, field):
    """None values are missing observations; malformed sources are unusable."""
    try:
        if type(rows) is not list:
            raise ValueError
        result = {}
        previous = None
        for row in rows:
            if type(row) is not dict:
                raise ValueError
            start = _stamp(datetime.fromisoformat(row["start"]))
            end = _stamp(datetime.fromisoformat(row["end"]))
            if end - start != BIN or (previous is not None and start < previous):
                raise ValueError
            previous = end
            value = row.get(field)
            if value is not None:
                result[end] = _number(value)
        return result
    except (ValueError, TypeError, KeyError, OverflowError):
        return {}


def _energy(rows, start, finish):
    if finish is None or finish <= start or start not in rows or finish not in rows:
        return None
    value = rows[finish] - rows[start]
    return value if math.isfinite(value) and value >= 0 else None


def _degree_days(rows, start, finish, reference):
    if reference is None or finish is None or finish <= start:
        return None
    first = start + BIN
    if first not in rows or finish not in rows:
        return None
    points = sorted((end, temp) for end, temp in rows.items() if first <= end <= finish)
    total = max(0.0, reference - points[0][1]) / 288
    for (before, left), (after, right) in zip(points, points[1:]):
        count = (after - before) // BIN
        if count - 1 > 12:
            return None
        for index in range(1, count + 1):
            weight = index / count
            temp = left * (1 - weight) + right * weight
            total += max(0.0, reference - temp) / 288
    return total if math.isfinite(total) else None


def _latest(rows, start, cutoff):
    finish = max((end for end in rows if start < end <= cutoff), default=None)
    return finish if finish is not None and cutoff - finish <= BIN else None


def daily_metrics(
    energy_rows,
    weather_rows,
    *,
    yesterday: datetime,
    midnight: datetime,
    cutoff: datetime,
    reference_c: float,
) -> dict[str, float | None]:
    """Calculate each source independently, aligning today's ends when possible.

    Rows carry the cumulative sum or interval mean at their ISO interval end.
    Yesterday and midnight are successive local calendar midnights. cutoff is
    an already floored local time today. Nothing consults the current clock.
    Missing/invalid sources return None without suppressing the other source.
    Internal weather gaps of at most twelve bins are interpolated; endpoints
    are never extrapolated. Ratios use unrounded, identically bounded values.
    """
    empty = dict.fromkeys(NAMES)
    try:
        start, today, stop = (_stamp(value) for value in (yesterday, midnight, cutoff))
        if (
            any(
                (value.hour, value.minute, value.second, value.microsecond)
                != (0, 0, 0, 0)
                for value in (yesterday, midnight)
            )
            or (midnight.date() - yesterday.date()).days != 1
            or cutoff.date() != midnight.date()
            or not start < today <= stop
        ):
            return empty
    except (ValueError, TypeError, OverflowError):
        return empty
    try:
        reference = _number(reference_c)
    except (ValueError, OverflowError):
        reference = None
    energy = _rows(energy_rows, "sum")
    weather = _rows(weather_rows, "mean")
    energy_end, weather_end = (_latest(rows, today, stop) for rows in (energy, weather))
    if energy_end is not None and weather_end is not None:
        common = _latest(energy.keys() & weather.keys(), today, stop)
        if common is not None:
            energy_end = weather_end = common
    values = {}
    for suffix, begin, energy_finish, weather_finish in (
        ("yesterday", start, today, today),
        ("today", today, energy_end, weather_end),
    ):
        kwh = _energy(energy, begin, energy_finish)
        kd = _degree_days(weather, begin, weather_finish, reference)
        ratio = (
            kwh / kd
            if kwh is not None
            and kd is not None
            and kd > 0
            and energy_finish == weather_finish
            else None
        )
        for name, value in (("energy", kwh), ("degree_days", kd), ("intensity", ratio)):
            values[f"{name}_{suffix}"] = (
                round(value, 3) if value is not None and math.isfinite(value) else None
            )
    return values
