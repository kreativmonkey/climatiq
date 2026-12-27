"""Bounded, in-memory reporting quality; standard library only.

Optional max age accepts 1..3600 seconds. Room freshness follows the sensor's
learned report interval (see cadence.py); it is learned from every real report,
fresh or not, and may be seeded from Recorder after a restart. A previously
observed value may still be used separately for bounded setpoint control.
Room sensors are classified from their own report history as "fixed" (tight
interval distribution) or "on_change" (frequent reports while the value
changes, rare or heartbeat reports while it is constant). Silence beyond the
freshness limit is judged from context the caller already has: a fixed sensor
missing a beat is suspicious; an on_change sensor's silence is plausible while
no heartbeat is overdue, the expected change over the silent span (forecast or
heating head, supplied by the caller) stays below one learned resolution step,
and the silence is no longer than 1.5 times the longest quiet interval seen
(at least 30 min, at most 6 h).
The AC power meter uses the same learned judgement (learned=True). Its quiet
spans over 20 min are kept apart from the 32-interval history for 24 h, so
report bursts cannot push them out; its Recorder seed counts for the first
24 h or until six live quiet spans exist. Its first report after an outage,
or after an HA start (expect_restore), is a startup value (a restore write,
as in cadence.report_segments) and defines no interval. Its context is the plant's own operating state
(PlantChange): a compressor start or stop the meter fails to answer.
For optional inputs, three typical report periods (at least 60 s) mark a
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

from . import cadence

MAX_OPTIONAL_AGE_S = 3600
LAST_KNOWN_MAX_AGE_S = cadence.MAX_INTERVAL_S
CADENCE_WINDOW = 32
MIN_INTERVALS = 3
FROZEN_MIN_S = 3600
RESPONSE_MIN_S = 1800
MIN_FROZEN_REPORTS = 6
PATTERN_MAX_S = cadence.PATTERN_MAX_S
MIN_PATTERN = 6
FIXED_SHARE = 0.8
FIXED_BAND = (0.8, 1.25)
# A finer resolution changes nearly every report even at a fixed cadence.
FINE_RESOLUTION_K = 0.05
# A steady drift changes every report; fixed needs some repeated values.
MIN_REPEAT_SHARE = 0.2
DEFAULT_RESOLUTION_K = 0.1
# A learned meter remembers long quiet spans (and its Recorder seed) this long.
QUIET_MEMORY_S = 24 * 3600


def classify(history, resolution=None):
    """Return (pattern, heartbeat_s) from [(interval_s, value_changed), ...].

    fixed: at least 80 % of intervals within 0.8..1.25 of the median, so an
    occasional missed beat (2 T) does not change the class, and at least 20 %
    repeated values or a resolution finer than 0.05 K (such a sensor changes
    nearly every report). Regular reports that all changed at a coarse
    resolution (a steady drift) stay unknown. Otherwise on_change.
    The heartbeat is the median interval of reports that repeated the value,
    when at least two such reports exist.
    """
    if len(history) < MIN_PATTERN:
        return "unknown", None
    intervals = [interval for interval, _ in history]
    middle = median(intervals)
    close = sum(
        FIXED_BAND[0] * middle <= interval <= FIXED_BAND[1] * middle
        for interval in intervals
    )
    repeats = [interval for interval, changed in history if not changed]
    if close >= FIXED_SHARE * len(intervals):
        if len(repeats) >= MIN_REPEAT_SHARE * len(intervals) or (
            resolution is not None and resolution < FINE_RESOLUTION_K
        ):
            return "fixed", None
        return "unknown", None
    return "on_change", median(repeats) if len(repeats) >= 2 else None


def quiet_max_s(history, seeded=None):
    """Longest plausible silence: 1.5 x the longest interval seen, 30 min..6 h.

    seeded is the longest Recorder gap; it counts until live history suffices.
    """
    longest = max((interval for interval, _ in history), default=0)
    if seeded and len(history) < MIN_PATTERN:
        longest = max(longest, seeded)
    return min(PATTERN_MAX_S, max(cadence.GAP * longest, cadence.MAX_INTERVAL_S))


def judge_silence(
    pattern,
    heartbeat,
    resolution,
    age,
    *,
    expected_change_k,
    sibling_alive,
    cap,
    forecast_available=False,
    change_expected=False,
):
    """Silence beyond the freshness limit: ("plausible"|"suspicious", reason).

    forecast_available is True when context can tell whether a change is due
    (a thermal forecast; for a power meter, a known plant operating state).
    change_expected is that context's own verdict that a report is overdue.
    """
    if pattern != "on_change":
        return "suspicious", "report_overdue"
    if heartbeat is not None and age > cadence.MISSED * heartbeat and not sibling_alive:
        return "suspicious", "heartbeat_missed"
    # Without a thermal forecast, trust silence for 30 min only. A quiet head
    # is no evidence of a stable room; a rising head still counts below.
    if not forecast_available:
        cap = min(cap, cadence.MAX_INTERVAL_S)
    if age > cap:
        return "suspicious", "silence_too_long"
    step = resolution or DEFAULT_RESOLUTION_K
    if change_expected or (expected_change_k is not None and expected_change_k >= step):
        return "suspicious", "change_expected"
    return "plausible", "stable_context"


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
        self._seed = None
        self._seed_pattern = None
        self._seed_longest = None
        self._room = False
        self._learned = False
        self._seed_at = None
        self._startup = None
        self._restore = False
        self._source = None
        self._intervals = deque(maxlen=CADENCE_WINDOW)
        self._history = deque(maxlen=CADENCE_WINDOW)
        self._quiet = deque(maxlen=CADENCE_WINDOW)
        self._steps = deque(maxlen=CADENCE_WINDOW)
        self._silence = "none"
        self._reported = None
        self._changed = None
        self._value = None
        self._now = None
        self._broken = True
        self._episode = None

    def _advance(self, reported, changed, value):
        self._reported, self._changed, self._value = reported, changed, value
        self._broken = False

    def seed(self, entity_id, interval, pattern=None, longest=None):
        """Bootstrap one entity's cadence, pattern and quiet span until live."""
        if isinstance(entity_id, str) and cadence.valid(interval):
            self._seed = (entity_id, float(interval))
            if pattern in ("fixed", "on_change"):
                self._seed_pattern = (entity_id, pattern)
            if type(longest) in (int, float) and 0 < longest <= PATTERN_MAX_S:
                self._seed_longest = (entity_id, float(longest))
                self._seed_at = None

    def expect_restore(self):
        """The next first report may be a restore write (HA is starting)."""
        self._restore = True

    def _quiet_max(self):
        seeded = self._seed_longest
        mine = seeded and (self._source is None or self._source[0] == seeded[0])
        if not self._learned:
            return quiet_max_s(self._history, seeded[1] if mine else None)
        now = self._now or 0
        while self._quiet and now - self._quiet[0][0] > QUIET_MEMORY_S:
            self._quiet.popleft()
        spans = [span for _, span in self._quiet]
        if (
            mine
            and len(spans) < MIN_PATTERN
            and (self._seed_at is None or now - self._seed_at <= QUIET_MEMORY_S)
        ):
            spans.append(seeded[1])
        return quiet_max_s([*self._history, *((span, False) for span in spans)])

    def typical(self):
        """Live cadence once real reports agree on one, else the seed, else
        the median of the live intervals.

        A few startup reads or bursts right after a restart are no cadence:
        live intervals count only as a consistent cluster (cadence._cluster).
        """
        if len(self._intervals) >= MIN_INTERVALS:
            live = cadence._cluster(
                list(self._intervals), MIN_INTERVALS, cadence.MIN_CLUSTER_SHARE
            )
            if live is not None:
                return live
        if self._seed and (self._source is None or self._source[0] == self._seed[0]):
            return self._seed[1]
        # No seed to fall back to (a new sensor, not a restart): the median.
        if len(self._intervals) >= MIN_INTERVALS:
            return median(self._intervals)
        return None

    def pattern(self):
        """Return (pattern, heartbeat_s, resolution_k) learned from reports."""
        resolution = round(min(self._steps), 3) if self._steps else None
        pattern, heartbeat = classify(self._history, resolution)
        seeded = self._seed_pattern
        if (
            pattern == "unknown"
            and len(self._history) < MIN_PATTERN
            and seeded
            and (self._source is None or self._source[0] == seeded[0])
        ):
            pattern = seeded[1]
        return pattern, heartbeat, resolution

    def _result(self, status, age, changed_age, limit, reason, weight=None):
        typical = self.typical()
        effective = min(limit, max(60, 3 * typical)) if typical is not None else limit
        result = {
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
        if self._room:
            pattern, heartbeat, resolution = self.pattern()
            # While the pattern is unknown, keep the 30 min bootstrap alert.
            silent_after = (
                cadence.silent_s(typical) if pattern != "unknown" else None
            ) or LAST_KNOWN_MAX_AGE_S
            expected = typical if pattern != "on_change" else heartbeat
            result.update(
                late_after_s=limit,
                silent_after_s=round(silent_after, 3),
                # Plausible silence never raises the not-reporting repair.
                silent=self._silence != "plausible"
                and age is not None
                and age > silent_after,
                pattern=pattern,
                heartbeat_s=round(heartbeat, 3) if heartbeat is not None else None,
                resolution_k=resolution,
                expected_next_s=round(expected, 3) if expected is not None else None,
                silence=self._silence,
                quiet_max_s=round(self._quiet_max(), 3),
            )
            if self._learned:
                result["startup_value"] = (
                    self._reported is not None and self._reported == self._startup
                )
        return result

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
        expected_change_k=None,
        sibling_alive=False,
        forecast_available=False,
        learned=False,
        change_expected=False,
    ):
        """Return JSON-safe quality; invalid configuration raises ValueError.

        state is HA-State-like: state, last_reported, last_changed, entity_id and
        optional attributes.unit_of_measurement. No HA access, I/O or persistence.
        Internal evidence has no timestamp here: its freshness is caller-owned.
        Room silence context (caller-owned): expected_change_k is the change in
        K the forecast or a heating head expects over the silent span (heating
        is folded in there, never a verdict on its own); forecast_available is
        True only with a thermal forecast (without one, plausible silence ends
        after 30 min); sibling_alive is True while a sibling sensor on the same
        device keeps reporting.
        A frozen-room veto must check both status == "suspect" and
        reason == "frozen_with_response"; other suspect reasons are diagnostics.
        learned=True judges a non-room input (the power meter) like a room
        sensor: learned cadence and pattern instead of max_age_s.
        """
        now = _stamp(now_datetime)
        if now is None or type(max_age_s) not in (int, float):
            raise ValueError("An aware time and numeric max age are required")
        limit = _number(max_age_s)
        if limit is None or not 1 <= limit <= MAX_OPTIONAL_AGE_S:
            raise ValueError("max_age_s must be in [1, 3600]")
        learn = room or learned is True
        self._room = learn
        self._learned = learn and not room
        self._silence = "none"
        # Learned limits derive from the cadence, never from max_age_s.
        limit = cadence.fresh_s(self.typical()) if learn else limit
        horizon = LAST_KNOWN_MAX_AGE_S if learn else limit
        if self._now is not None and now < self._now:
            self.__init__()
            self._room, self._learned = learn, learn and not room
            self._now = now
            return self._result("suspect", None, None, limit, "clock_reversed")
        interrupted = self._now is not None and now - self._now > horizon
        self._now = now
        if self._learned and self._seed_at is None:
            self._seed_at = now
        if state is None:
            self._episode, self._broken = None, True
            return self._result("missing", None, None, limit, "missing_state")
        attrs = getattr(state, "attributes", {})
        unit = attrs.get("unit_of_measurement") if isinstance(attrs, Mapping) else None
        source = (getattr(state, "entity_id", None), unit)
        if source != self._source:
            kept = (
                self._seed,
                self._seed_pattern,
                self._seed_longest,
                self._seed_at,
                self._restore,
            )
            self.__init__()
            (
                self._seed,
                self._seed_pattern,
                self._seed_longest,
                self._seed_at,
                self._restore,
            ) = kept
            self._room, self._learned = learn, learn and not room
            self._source, self._now = source, now
            interrupted = True
            limit = cadence.fresh_s(self.typical()) if learn else limit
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
        if self._learned and reported != self._reported:
            if self._broken and (self._reported is not None or self._restore):
                # First report after an outage or an HA start: a restore write.
                self._startup = reported
                self._restore = False
            elif self._reported == self._startup:
                # The span since the restore write is no cadence evidence.
                self._broken = True
        if learn:
            # Learn from every real report, also one first seen after the
            # freshness limit; staleness must never stop learning.
            if reported != self._reported and age <= horizon:
                if self._reported is not None and not self._broken:
                    interval = reported - self._reported
                    moved = value != self._value
                    if self._learned and changed > self._reported:
                        # The meter left this value and came back between two
                        # polls. That is a change, not a heartbeat. Sources
                        # with force_update look the same and teach none.
                        moved = True
                    if cadence.MIN_GAP_S <= interval <= PATTERN_MAX_S:
                        self._history.append((interval, moved))
                        # Only spans this long can raise quiet_max above 30 min.
                        if (
                            self._learned
                            and interval > cadence.MAX_INTERVAL_S / cadence.GAP
                        ):
                            self._quiet.append((reported, interval))
                        now_c = _room_c(value, unit)
                        then_c = _room_c(self._value, unit)
                        if moved and None not in (now_c, then_c):
                            if abs(now_c - then_c) >= 0.001:
                                self._steps.append(abs(now_c - then_c))
                    if not interrupted and cadence.MIN_GAP_S <= interval <= horizon:
                        self._intervals.append(interval)
                        limit = cadence.fresh_s(self.typical())
            if age > limit:
                self._episode = None
                self._advance(reported, changed, value)
                pattern, heartbeat, resolution = self.pattern()
                self._silence, reason = judge_silence(
                    pattern,
                    heartbeat,
                    resolution,
                    age,
                    expected_change_k=_number(expected_change_k),
                    sibling_alive=sibling_alive is True,
                    cap=self._quiet_max(),
                    forecast_available=forecast_available is True,
                    change_expected=change_expected is True,
                )
                if self._silence == "plausible":
                    return self._result("stable", age, changed_age, limit, reason)
                return self._result("stale", age, changed_age, limit, reason)
        elif age > limit:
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
                if not interrupted and 0 < interval <= horizon:
                    if not learn and interval >= cadence.MIN_GAP_S:
                        self._intervals.append(interval)
                else:
                    reset = True
            self._advance(reported, changed, value)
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


# HA hvac_action values: the unit's own statement whether it delivers output.
ACTIVE_ACTIONS = frozenset({"heating", "cooling", "drying", "preheating", "defrosting"})
IDLE_ACTIONS = frozenset({"idle", "off", "fan"})


def _activity(device):
    """True/False when the unit reports output on or off, else None."""
    action = device.attributes.get("hvac_action")
    if action in ACTIVE_ACTIONS:
        return True
    if action in IDLE_ACTIONS or (action is None and device.state == "off"):
        return False
    return None


class PlantChange:
    """The plant's own operating state as context for an on-change power meter.

    Only a flip of output activity (hvac_action active <-> idle/off) can move
    the compressor power; mode, setpoint and fan changes without such a flip
    leave it unchanged. Flips are tracked per unit. A flip that reverses
    before it is answered cancels out (short cycling, net zero).
    A flip is answered by a meter step in its direction (a stop lowers the
    power) larger than twice the meter's median report-to-report change, so
    jitter is no answer. The step counts when reported after the unit's last
    report still showing the old state (as last seen; HA keeps no older one),
    at most the unit's polling skew before the flip: a polled entity may show
    the flip after the meter. The skew is the unit's learned median report
    gap, or the meter's fresh limit while unknown.
    While a flip is unanswered, the held value is no current observation
    (pending: no learning label). After the reaction window it counts as
    unanswered; silence is suspicious only for a kind (start/stop) the meter
    answered reliably before: at least three of its recent flips and 80 %.
    hvac_action may be derived from setpoint vs temperature and flip without
    any power change; such flips make the kind unreliable, never suspicious.
    The window is 1.5 x the longest answer lag, at least the meter's fresh
    limit, once three lags are known; 30 min until then. Units in an unknown
    state are left out. One instance per meter; no HA access or persistence.
    """

    def __init__(self):
        self._units = {}
        self._flips = {}
        self._reports = deque(maxlen=2 * CADENCE_WINDOW)
        self._steps = deque(maxlen=CADENCE_WINDOW)
        self._lags = deque(maxlen=CADENCE_WINDOW)
        self._outcomes = {
            True: deque(maxlen=CADENCE_WINDOW),
            False: deque(maxlen=CADENCE_WINDOW),
        }
        self._known_units = self._active_units = 0
        self.window_s = LAST_KNOWN_MAX_AGE_S
        self.pending = False

    @staticmethod
    def _known(device):
        attrs = getattr(device, "attributes", None)
        return (
            isinstance(attrs, Mapping)
            and isinstance(getattr(device, "entity_id", None), str)
            and not attrs.get("restored")
            and not attrs.get("assumed_state")
            and getattr(device, "state", None) not in (None, "unknown", "unavailable")
            and _stamp(getattr(device, "last_updated", None)) is not None
        )

    def _reliable(self, kind):
        outcomes = self._outcomes[kind]
        answered = sum(outcomes)
        return answered >= MIN_INTERVALS and answered >= FIXED_SHARE * len(outcomes)

    def summary(self):
        """JSON-safe diagnostics: is there any activity signal at all?"""
        return {
            "units": self._known_units,
            "units_with_activity": self._active_units,
            "start_answers": f"{sum(self._outcomes[True])}/{len(self._outcomes[True])}",
            "stop_answers": f"{sum(self._outcomes[False])}/{len(self._outcomes[False])}",
            "pending_flips": len(self._flips),
        }

    def _held(self, earliest):
        """The meter value in effect at earliest (last report not after it)."""
        held = None
        for reported, value in self._reports:
            if reported > earliest:
                break
            held = value
        return held

    def observe(self, devices, meter, now_datetime, typical=None):
        """Return QualityTracker.observe context: forecast_available (some
        unit's state is known) and change_expected (an unanswered flip of a
        reliably answered kind). Sets self.pending while a flip is open."""
        now = _stamp(now_datetime)
        reported = _stamp(getattr(meter, "last_reported", None))
        value = _number(getattr(meter, "state", None))
        if (
            reported is not None
            and value is not None
            and (not self._reports or reported > self._reports[-1][0])
        ):
            if self._reports and value != self._reports[-1][1]:
                self._steps.append(abs(value - self._reports[-1][1]))
            self._reports.append((reported, value))
        known = [d for d in devices or () if self._known(d)] if now else []
        self._known_units = len(known)
        self._active_units = 0
        for device in known:
            active = _activity(device)
            self._active_units += active is not None
            updated = _stamp(device.last_updated)
            seen = _stamp(getattr(device, "last_reported", None)) or updated
            previous = self._units.get(device.entity_id)
            gaps = previous[2] if previous else deque(maxlen=CADENCE_WINDOW)
            if previous and seen - previous[1] >= cadence.MIN_GAP_S:
                gaps.append(seen - previous[1])
            if previous and None not in (previous[0], active) and previous[0] != active:
                if device.entity_id in self._flips:
                    # Reversed before any answer: net zero.
                    del self._flips[device.entity_id]
                else:
                    at = min(now, updated)
                    skew = (
                        median(gaps)
                        if len(gaps) >= MIN_INTERVALS
                        else cadence.fresh_s(typical)
                    )
                    earliest = max(min(previous[1], at), at - skew)
                    held = self._held(earliest)
                    if held is not None:
                        self._flips[device.entity_id] = {
                            "at": at,
                            "kind": active,
                            "earliest": earliest,
                            "held": held,
                            "counted": False,
                            "suspicious": False,
                        }
            self._units[device.entity_id] = (active, seen, gaps)
        for entity in set(self._units) - {d.entity_id for d in known}:
            del self._units[entity]
        self.window_s = (
            min(
                LAST_KNOWN_MAX_AGE_S,
                max(cadence.fresh_s(typical), cadence.GAP * max(self._lags)),
            )
            if len(self._lags) >= MIN_INTERVALS
            else LAST_KNOWN_MAX_AGE_S
        )
        step = 2 * median(self._steps) if len(self._steps) >= MIN_PATTERN else 0
        latest = self._reports[-1] if self._reports else None
        expected = self.pending = False
        for entity, flip in list(self._flips.items()):
            moved = latest[1] - flip["held"] if latest else 0
            if (
                latest
                and latest[0] > flip["earliest"]
                and (moved if flip["kind"] else -moved) > step
            ):
                if not flip["counted"]:
                    self._outcomes[flip["kind"]].append(True)
                    lag = latest[0] - flip["at"]
                    if 0 <= lag <= LAST_KNOWN_MAX_AGE_S:
                        self._lags.append(lag)
                del self._flips[entity]
                continue
            if now - flip["at"] <= self.window_s:
                self.pending = True
                continue
            if not flip["counted"]:
                # Judged on earlier evidence; this silence counts from now on.
                flip["suspicious"] = self._reliable(flip["kind"])
                self._outcomes[flip["kind"]].append(False)
                flip["counted"] = True
            if flip["suspicious"] and known:
                expected = self.pending = True
            else:
                del self._flips[entity]
        return {"forecast_available": bool(known), "change_expected": expected}
