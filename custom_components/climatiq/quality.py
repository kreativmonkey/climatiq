"""Bounded, in-memory reporting quality; standard library only.

Optional max age accepts 1..3600 seconds. Fresh room evidence is capped at 300 s. A previously observed
value may still be used separately for bounded setpoint control.
After three intervals, three typical report periods (at least 60 s) mark a
report late (weight 0.5), never tighten the caller's stale limit.
Frozen-room suspicion requires an observed hour of unchanged, fresh reports,
continuous elevated heating demand, and an independent 2 K internal rise held
for 30 minutes. It is a diagnostic, not proof of failure or a control command.
setpoint_c/internal_c must be fresh Celsius readings supplied by the caller.
"""

from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
import math
from statistics import median

MAX_OPTIONAL_AGE_S = 3600
ROOM_MAX_AGE_S = 300
LAST_KNOWN_MAX_AGE_S = 30 * 60
CADENCE_WINDOW = 32
MIN_INTERVALS = 3
FROZEN_MIN_S = 3600
RESPONSE_MIN_S = 1800
MIN_FROZEN_REPORTS = 6


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _stamp(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc).timestamp()


def _room_c(value, unit):
    if unit == "°C":
        return value
    if unit == "°F":
        return (value - 32) * 5 / 9
    return value - 273.15 if unit == "K" else None


class SiblingEvidence:
    """Observed sibling activity only: never a temperature reading or timestamp.

    One tracker per room. Caller verifies that both entities belong to device_id
    and owns temperature age limits. Two distinct humidity reports after the
    unchanged temperature report must span >=120 s, with no report/poll gap
    >600 s. Identical polls cannot create evidence. Invalid input discards the
    sequence; no HA access, persistence, inferred reports or sample generation.
    """

    def __init__(self):
        self._source = None
        self._now = None
        self._first = None
        self._last = None
        self._humidity = None

    @staticmethod
    def _read(state, now, humidity=False):
        attrs = getattr(state, "attributes", None)
        entity = getattr(state, "entity_id", None)
        if (
            not isinstance(attrs, Mapping)
            or not isinstance(entity, str)
            or not entity.startswith("sensor.")
            or entity == "sensor."
            or attrs.get("restored")
            or attrs.get("assumed_state")
        ):
            return None
        value = _number(getattr(state, "state", None))
        reported = _stamp(getattr(state, "last_reported", None))
        changed = _stamp(getattr(state, "last_changed", None))
        unit = attrs.get("unit_of_measurement")
        if (
            value is None
            or reported is None
            or changed is None
            or changed > reported
            or reported > now
            or (
                humidity
                and (unit != "%" or not 0 <= value <= 100 or now - reported > 600)
            )
            or (not humidity and unit not in ("°C", "°F", "K"))
        ):
            return None
        return entity, unit, reported, changed, value

    def observe(self, temperature, humidity, device_id, now):
        """Return bool evidence; invalid caller clock raises ValueError and resets."""
        stamp = _stamp(now)
        if stamp is None:
            self.__init__()
            raise ValueError("now must be timezone aware")
        if self._now is not None and stamp < self._now:
            self.__init__()
            return False
        temp = self._read(temperature, stamp)
        wet = self._read(humidity, stamp, humidity=True)
        if (
            not isinstance(device_id, str)
            or not device_id.strip()
            or temp is None
            or wet is None
            or temp[0] == wet[0]
        ):
            self.__init__()
            return False
        source = (device_id, temp, wet[:2])
        if (
            self._source is not None
            and self._source[0] == device_id
            and self._source[1][0] == temp[0]
        ):
            previous = self._source[1]
            if temp[2] < previous[2] or (temp[2] == previous[2] and temp != previous):
                self.__init__()
                return False
        if source != self._source or (
            self._now is not None and stamp - self._now > 600
        ):
            self.__init__()
            self._source = source
        self._now = stamp
        reported = wet[2]
        if reported <= temp[2]:
            self._first = self._last = self._humidity = None
            return False
        if self._last is not None:
            if (
                reported < self._last
                or wet[3] < self._humidity[3]
                or (reported == self._last and wet != self._humidity)
            ):
                self.__init__()
                return False
            if reported - self._last > 600:
                self._first = None
        if self._first is None:
            self._first = reported
        self._last, self._humidity = reported, wet
        return reported - self._first >= 120


class QualityTracker:
    """Use one instance per source; source/unit changes discard learned context."""

    def __init__(self):
        self._source = None
        self._intervals = deque(maxlen=CADENCE_WINDOW)
        self._reported = None
        self._changed = None
        self._value = None
        self._now = None
        self._broken = True
        self._episode = None

    def _result(self, status, age, changed_age, limit, reason, weight=None):
        typical = (
            median(self._intervals) if len(self._intervals) >= MIN_INTERVALS else None
        )
        effective = min(limit, max(60, 3 * typical)) if typical is not None else limit
        return {
            "status": status,
            "age_s": round(age, 3) if age is not None else None,
            "weight": (1.0 if status in ("fresh", "stable") else 0.0)
            if weight is None
            else weight,
            "typical_interval_s": round(typical, 3) if typical is not None else None,
            "cadence_samples": len(self._intervals),
            "max_age_s": limit,
            "effective_max_age_s": limit,
            "late_after_s": effective,
            "last_change_age_s": round(changed_age, 3)
            if changed_age is not None
            else None,
            "reason": reason,
        }

    def _frozen(self, now, new_report, room_c, heating, setpoint_c, internal_c, reset):
        demanded = (
            heating is True
            and room_c is not None
            and setpoint_c is not None
            and internal_c is not None
            and setpoint_c >= room_c + 1
        )
        if reset or not demanded:
            self._episode = None
        if not demanded:
            return False
        if new_report:
            if self._episode is None or self._episode["setpoint"] != setpoint_c:
                self._episode = {
                    "since": now,
                    "last": now,
                    "internal": internal_c,
                    "setpoint": setpoint_c,
                    "response": None,
                    "reports": 0,
                }
            episode = self._episode
            episode["last"] = now
            episode["reports"] = min(episode["reports"] + 1, MIN_FROZEN_REPORTS)
            if internal_c - episode["internal"] >= 2 and internal_c >= room_c + 1:
                if episode["response"] is None:
                    episode["response"] = now
            else:
                episode["response"] = None
        elif self._episode is not None:
            if setpoint_c != self._episode["setpoint"]:
                self._episode = None
            elif internal_c - self._episode["internal"] < 2 or internal_c < room_c + 1:
                # Preserve the baseline while waiting for a rise. Polls may
                # break sustained response, but cannot manufacture reports.
                self._episode["response"] = None
        episode = self._episode
        return bool(
            episode
            and episode["reports"] >= MIN_FROZEN_REPORTS
            and episode["last"] - episode["since"] >= FROZEN_MIN_S
            and episode["response"] is not None
            and episode["last"] - episode["response"] >= RESPONSE_MIN_S
        )

    def observe(
        self,
        state,
        now_datetime,
        *,
        max_age_s=600,
        room=False,
        heating=False,
        setpoint_c=None,
        internal_c=None,
    ):
        """Return JSON-safe quality; invalid configuration raises ValueError.

        state is HA-State-like: state, last_reported, last_changed, entity_id and
        optional attributes.unit_of_measurement. No HA access, I/O or persistence.
        Internal evidence has no timestamp here: its freshness is caller-owned.
        A frozen-room veto must check both status == "suspect" and
        reason == "frozen_with_response"; other suspect reasons are diagnostics.
        """
        now = _stamp(now_datetime)
        if now is None or type(max_age_s) not in (int, float):
            raise ValueError("An aware time and numeric max age are required")
        limit = _number(max_age_s)
        if limit is None or not 1 <= limit <= MAX_OPTIONAL_AGE_S:
            raise ValueError("max_age_s must be in [1, 3600]")
        limit = min(limit, ROOM_MAX_AGE_S) if room else limit
        if self._now is not None and now < self._now:
            self.__init__()
            self._now = now
            return self._result("suspect", None, None, limit, "clock_reversed")
        interrupted = self._now is not None and now - self._now > limit
        self._now = now
        if state is None:
            self._episode, self._broken = None, True
            return self._result("missing", None, None, limit, "missing_state")
        attrs = getattr(state, "attributes", {})
        unit = attrs.get("unit_of_measurement") if isinstance(attrs, Mapping) else None
        source = (getattr(state, "entity_id", None), unit)
        if source != self._source:
            self.__init__()
            self._source, self._now = source, now
            interrupted = True
        value = _number(getattr(state, "state", None))
        reported = _stamp(getattr(state, "last_reported", None))
        changed = _stamp(getattr(state, "last_changed", None))
        if value is None:
            self._episode, self._broken = None, True
            return self._result("missing", None, None, limit, "invalid_value")
        if (
            reported is None
            or changed is None
            or changed > reported
            or reported > now
            or (self._reported is not None and reported < self._reported)
            or (self._changed is not None and changed < self._changed)
            or (reported == self._reported and value != self._value)
        ):
            self._episode, self._broken = None, True
            return self._result("suspect", None, None, limit, "invalid_timestamps")
        age, changed_age = now - reported, now - changed
        if age > limit:
            self._episode, self._broken = None, True
            return self._result("stale", age, changed_age, limit, "report_overdue")
        new_report = reported != self._reported
        reset = (
            interrupted
            or self._broken
            or value != self._value
            or changed != self._changed
        )
        if new_report:
            if self._reported is not None and not self._broken:
                interval = reported - self._reported
                if not interrupted and 0 < interval <= limit:
                    self._intervals.append(interval)
                else:
                    reset = True
            self._reported, self._changed, self._value = reported, changed, value
            self._broken = False
        suspect = self._frozen(
            now,
            new_report,
            _room_c(value, unit) if room else None,
            heating,
            _number(setpoint_c),
            _number(internal_c),
            reset,
        )
        if suspect:
            return self._result(
                "suspect", age, changed_age, limit, "frozen_with_response", 0.25
            )
        if age > self._result("fresh", age, changed_age, limit, None)["late_after_s"]:
            return self._result("late", age, changed_age, limit, "report_late", 0.5)
        return self._result(
            "stable" if changed < reported else "fresh",
            age,
            changed_age,
            limit,
            "reported_unchanged" if changed < reported else "recent_report",
        )
