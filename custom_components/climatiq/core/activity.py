"""When a room is usually in use, learned from its presence sensors. No I/O.

The share of days with activity per local hour lowers the comfort target inside
the configured range in hours in which the room is normally empty. It is never
raised: in closed-loop simulation that cost what the night had saved and pushed
rooms over their limit. A sensor without contrast, for example one that hangs,
shows no pattern and lowers nothing.
"""

from datetime import datetime, timedelta

HOURS = 24
SPAN_DAYS = 14
MIN_DAYS = 3
# Someone passing through is no use of the room.
ACTIVE_S = 300
# Largest reduction as a share of the comfort range: halfway to its limit.
REACH = 0.25


def _hours(rows, end, zone):
    """Seconds observed and seconds active per (local date, hour)."""
    out = {}
    rows = sorted(rows, key=lambda r: r[0])
    for i, (start, state, *_) in enumerate(rows):
        if state not in ("on", "off"):
            continue
        stop = min(end, rows[i + 1][0] if i + 1 < len(rows) else end)
        while start < stop:
            local = datetime.fromtimestamp(start, zone)
            into = local.minute * 60 + local.second + local.microsecond / 1e6
            until = min(stop, start + max(1, 3600 - into))
            seen = out.setdefault((local.date(), local.hour), [0.0, 0.0])
            seen[0] += until - start
            seen[1] += (until - start) * (state == "on")
            start = until
    return out


def _shares(rows, end, zone):
    """Share of days with activity for each hour, None without enough days."""
    days, seen, used = [[] for _ in range(HOURS)], set(), set()
    for (day, hour), (observed, active) in _hours(rows, end, zone).items():
        if observed >= 1800 or active >= ACTIVE_S:
            days[hour].append(active >= ACTIVE_S)
            seen.add(day)
            if active >= ACTIVE_S:
                used.add(day)
    # A room without regular use has no usual hours, and a sensor that stopped
    # at "off" must not wear down what was learned before.
    if min(map(len, days)) < MIN_DAYS or len(used) < max(MIN_DAYS, len(seen) / 2):
        return None
    shares = [sum(d) / len(d) for d in days]
    return shares if max(shares) > min(shares) else None


def learn(histories, end, zone):
    """Hourly profile of a room from the histories of its sensors, or None."""
    found = [s for rows in histories if (s := _shares(rows, end, zone))]
    if not found:
        return None
    return [round(max(values), 3) for values in zip(*found, strict=True)]


def valid(record):
    return (
        isinstance(record, dict)
        and isinstance(record.get("sources"), list)
        and all(isinstance(s, str) for s in record["sources"])
        and isinstance(record.get("shares"), list)
        and len(record["shares"]) == HOURS
        and all(type(s) in (int, float) and 0 <= s <= 1 for s in record["shares"])
        and max(record["shares"]) > 0
    )


def restore(state):
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(k, str) and valid(v)}


def shift(shares, local, low, high):
    """Kelvin to move the target now: zero in the busiest hours, else below."""
    # Rooms warm up slowly: an hour counts as used if the next one is.
    use = max(shares[local.hour], shares[(local.hour + 1) % HOURS])
    return REACH * (high - low) * (use / max(shares) - 1)


def coming(shares, now, zone, low, high):
    """(timestamp, shift) of each local hour over the next day."""
    first = now - now % 900
    out = []
    for k in range(97):
        ts = first + 900 * k
        value = shift(shares, datetime.fromtimestamp(ts, zone), low, high)
        if not out or value != out[-1][1]:
            out.append((ts, value))
    return out


def start_of(end, zone):
    """First moment of the history worth reading."""
    return (datetime.fromtimestamp(end, zone) - timedelta(days=SPAN_DAYS)).timestamp()
