"""Recorded history as quarters for the learned waiting/running model.

The Recorder already holds days of operation. Reading them once spares a new
installation, or a new learning method, days of collecting the same again.
"""

from bisect import bisect_right
from math import isfinite

from .cadence import PATTERN_MAX_S
from .core.run_response import MAX_ROWS, QUARTER, running_level
from .fan_levels import _percent

SPAN_S = MAX_ROWS * QUARTER
BUCKET = 300
# The Recorder stores changes only. A steady room is quiet for hours, and a lost
# sensor ends with its own row, so this is the live limit for plausible silence.
ROOM_MAX_AGE_S = PATTERN_MAX_S
# Longest power dip within a run that is taken for a defrost, in buckets.
DIP = 3


def _number(value, low, high):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) and low <= number <= high else None


class Series:
    """Recorded reports of one entity. A value holds until the next report."""

    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda r: r[0])
        self.stamps = [r[0] for r in self.rows]

    def at(self, ts, max_age=None):
        i = bisect_right(self.stamps, ts) - 1
        if i < 0 or (max_age is not None and ts - self.stamps[i] > max_age):
            return None
        return self.rows[i]

    def between(self, start, end):
        return self.rows[
            bisect_right(self.stamps, start) : bisect_right(self.stamps, end)
        ]


class Recorded:
    """Frames of the past, shaped as the live controller builds them.

    ``states`` holds (timestamp, state, attributes) per entity, ``power`` the
    five-minute means of the meter as (start, watts). Live control opens no
    quarter during a defrost, so those times are left out here as well.
    """

    def __init__(self, units, outdoor, states, power, defrost=None):
        self.units, self.outdoor, self.defrost = units, outdoor, defrost
        self.states = {k: Series(v) for k, v in states.items()}
        self.power = {int(start): watts for start, watts in power}
        self.dips = self._find_dips()

    def _find_dips(self):
        """Short falls below half the running power before and after them."""
        found = set()
        level = running_level([[0, 0, 0, 0, 0, w] for w in self.power.values()])
        if level is None:
            return found
        # A standby that fluctuates has two levels of its own, far below a run.
        ordered = sorted(self.power.values())
        level = max(level, ordered[len(ordered) * 95 // 100] / 4)
        for start, before in self.power.items():
            if before <= level:
                continue
            low = []
            for k in range(1, DIP + 2):
                at = start + k * BUCKET
                watts = self.power.get(at)
                if watts is None:
                    break
                if watts < before / 2:
                    low.append(at)
                    continue
                if watts > level:
                    found.update(low)
                break
        return found

    def _defrosting(self, ts):
        """The sensor decides while it reports, the meter otherwise."""
        series = self.states.get(self.defrost)
        if series:
            rows = [series.at(ts - QUARTER), *series.between(ts - QUARTER, ts)]
            if all(row and row[1] in ("on", "off") for row in rows):
                return any(row[1] == "on" for row in rows)
        last = int(ts // BUCKET) * BUCKET - BUCKET
        return any(last - k * BUCKET in self.dips for k in range(3))

    def _value(self, entity, ts, low, high, max_age=None):
        series = self.states.get(entity)
        row = series.at(ts, max_age) if series else None
        return None if row is None else _number(row[1], low, high)

    def _watts(self, ts):
        """Median of the last three means: a short spike is no start."""
        last = int(ts // BUCKET) * BUCKET - BUCKET
        found = [self.power.get(last - k * BUCKET) for k in range(3)]
        return None if None in found else sorted(found)[1]

    def frame(self, ts):
        """What the controller would have read then, None if incomplete."""
        watts = self._watts(ts)
        outdoor = self._value(self.outdoor, ts, -60, 60)
        if watts is None or outdoor is None or self._defrosting(ts):
            return None
        units = []
        for unit in self.units:
            series = self.states.get(unit["climate"])
            row = series.at(ts) if series else None
            if row is None or row[1] not in ("heat", "off"):
                return None
            attributes = row[2]
            if attributes.get("hvac_action") == "defrosting":
                return None
            setpoint = _number(attributes.get("temperature"), 5, 40)
            room = self._value(unit["temperature"], ts, 5, 35, ROOM_MAX_AGE_S)
            if room is None or setpoint is None:
                return None
            before = self._value(
                unit["temperature"], ts - QUARTER, 5, 35, ROOM_MAX_AGE_S
            )
            units.append(
                {
                    "entity": unit["climate"],
                    "temperature": unit["temperature"],
                    "mode": row[1],
                    "room_c": room,
                    "setpoint_c": setpoint,
                    "fan": int(_percent(attributes.get("fan_mode")) or 0),
                    "trend": 0.0
                    if before is None
                    else max(-1.5, min(1.5, room - before)),
                    "head_c": _number(attributes.get("current_temperature"), 5, 60),
                    "reported_ts": ts,
                    "head_ts": ts,
                    "fresh": True,
                    "air_k_h": 0,
                    "air_source": "",
                }
            )
        return {
            "ts": ts,
            "power_w": watts,
            "power_fresh": True,
            "outdoor_c": outdoor,
            "units": units,
        }

    def quarters(self, end):
        """Readings per entity for quarters in which it heated alone, oldest first."""
        out = {}
        for k in range(MAX_ROWS, 0, -1):
            ts = end - k * QUARTER
            frame = self.frame(ts)
            heating = (
                [u for u in frame["units"] if u["mode"] == "heat"] if frame else []
            )
            if len(heating) != 1:
                continue
            unit = heating[0]
            # A command follows the reading that caused it, as in live quarters.
            row = self.states[unit["entity"]].at(ts + QUARTER / 2)
            setpoint = _number(row[2].get("temperature"), 5, 40)
            out.setdefault(unit["entity"], []).append(
                {
                    "ts": ts,
                    "room_c": unit["room_c"],
                    "trend": unit["trend"],
                    "setpoint_c": unit["setpoint_c"] if setpoint is None else setpoint,
                    "head_c": unit["head_c"],
                    "power_w": frame["power_w"],
                    "outdoor_c": frame["outdoor_c"],
                }
            )
        return out
