"""Conservative, standard-library-only inference from optional plant signals."""

from __future__ import annotations

from collections import deque
from statistics import median


class PlantEstimator:
    """Estimate compressor/defrost state; counters live only since construction."""

    def __init__(self, *, short_cycle_minutes: float = 10) -> None:
        self.threshold_s = max(0.0, float(short_cycle_minutes) * 60)
        self._standby = deque(maxlen=96)
        self._loads = deque(maxlen=96)
        self._intervals = deque(maxlen=256)
        self._last_at = None
        self._last_power_at = None
        self._last_power = None
        self._state = None
        self._run_started = None
        self._starts = None
        self._short_cycles = None

    def update(
        self,
        at: float,
        *,
        power_w: float | None,
        power_at: float | None,
        heating: bool | None,
        running: bool | None,
        defrost: bool | None,
        rate: float | None,
        humidity_known: bool,
    ) -> dict:
        now = float(at)
        fresh = self._fresh(power_w, power_at, now)
        report_at = float(power_at) if fresh else None
        if fresh and report_at != self._last_power_at:
            value = float(power_w)
            self._last_power_at, self._last_power = report_at, value
            (self._standby if heating is False else self._loads).append((now, value))

        state = self._power_state(now, heating) if fresh else None
        compressor, source = self._compressor(running, state)
        self._record_interval(now)
        self._account_cycles(compressor, now, preserve_idle=fresh)
        dstate, dsource = self._defrost(
            defrost, compressor, heating, rate, humidity_known, now
        )
        observed, running_time = self._window(now)
        duty = running_time / observed if observed else None
        expected = None
        if (
            heating is True
            and rate is not None
            and rate >= 0
            and observed >= 30 * 60
            and observed / 3600 >= 0.75
            and duty is not None
        ):
            expected = duty * float(rate)
        return {
            "compressor_state": compressor,
            "compressor_source": source,
            "defrost_state": dstate,
            "defrost_source": dsource,
            "expected_defrost_next_hour": expected,
            "observed_minutes": observed / 60 if observed else None,
            "duty_fraction": duty,
            "estimated_starts": self._starts,
            "estimated_short_cycles": self._short_cycles,
        }

    @staticmethod
    def _fresh(power_w, power_at, now):
        if power_w is None or power_at is None:
            return False
        try:
            return 0 <= float(power_w) and 0 <= now - float(power_at) <= 15 * 60
        except (TypeError, ValueError, OverflowError):
            return False

    def _power_state(self, now, heating):
        if heating is False:
            return "idle"
        standby = [v for timestamp, v in self._standby if now - timestamp <= 3600]
        loads = [v for timestamp, v in self._loads if now - timestamp <= 3600]
        if len(standby) < 2 or len(loads) < 2:
            return None
        base, load = median(standby), median(loads)
        delta = load - base
        standby_noise = median(abs(value - base) for value in standby)
        load_noise = median(abs(value - load) for value in loads)
        noise = max(1.0, 3 * standby_noise, 3 * load_noise)
        if delta <= noise:
            return None
        current = self._last_power
        on_level = base + delta * 0.45
        off_level = base + delta * 0.25
        if self._state == "running":
            if current >= off_level:
                return "running"
            if self._defrost_pattern(now, base, load):
                return "running"
            return "idle"
        if current >= on_level:
            return "running"
        if current <= off_level:
            return "idle"
        return None

    def _compressor(self, running, power_state):
        if running is True:
            return "running", "sensor"
        if running is False:
            return "idle", "sensor"
        if power_state in ("running", "idle"):
            return power_state, "power"
        return "uncertain", "unknown"

    def _defrost(self, defrost, compressor, heating, rate, humidity_known, now):
        if defrost is True:
            return "active", "sensor"
        if defrost is False:
            return "inactive", "sensor"
        if (
            heating is True
            and compressor == "running"
            and rate is not None
            and rate > 0
            and self._defrost_pattern(now, self._standby_value(), self._load_value())
        ):
            return "possible", "power"
        if heating is None or rate is None or not humidity_known:
            return "uncertain", "unknown"
        return "inactive", "power" if compressor != "uncertain" else "unknown"

    def _defrost_pattern(self, now, base, load):
        return (
            self._run_started is not None
            and now - self._run_started >= self.threshold_s
            and self._last_power_at is not None
            and now - self._last_power_at <= 3 * 60
            and base is not None
            and load is not None
            and load > base
            and self._last_power < base + (load - base) * 0.35
        )

    def _standby_value(self):
        return median(v for _, v in self._standby) if self._standby else None

    def _load_value(self):
        return median(v for _, v in self._loads) if self._loads else None

    def _record_interval(self, now):
        if self._last_at is not None and now >= self._last_at:
            gap = now - self._last_at
            if gap <= 3 * 60 and self._state in ("running", "idle"):
                self._intervals.append((now, gap, self._state == "running"))
        self._last_at = now

    def _window(self, now):
        cutoff = now - 3600
        while self._intervals and self._intervals[0][0] < cutoff:
            self._intervals.popleft()
        observed = sum(gap for _, gap, _ in self._intervals)
        running = sum(gap for _, gap, active in self._intervals if active)
        return observed, running

    def _account_cycles(self, compressor, now, *, preserve_idle):
        if compressor == "uncertain":
            self._run_started = None
            if not (preserve_idle and self._state == "idle"):
                self._state = None
            return
        if self._starts is None:
            self._starts, self._short_cycles = 0, 0
        if compressor == "running" and self._run_started is None:
            self._run_started = now
            if self._state == "idle":
                self._starts += 1
        elif compressor == "idle" and self._run_started is not None:
            if self._state == "running" and now - self._run_started < self.threshold_s:
                self._short_cycles += 1
            self._run_started = None
        self._state = compressor
