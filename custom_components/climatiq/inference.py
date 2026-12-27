"""Conservative, standard-library-only inference from optional plant signals."""

from __future__ import annotations

from collections import deque
from statistics import median
from math import isfinite


class PlantEstimator:
    """Estimate compressor/defrost state; counters live only since construction."""

    def __init__(self, *, short_cycle_minutes: float = 10) -> None:
        self.threshold_s = max(0.0, float(short_cycle_minutes) * 60)
        self._standby = deque(maxlen=96)
        self._loads = deque(maxlen=360)
        self._start_seen = False
        self._dip = None
        self._resumed = None
        # Lowest settled power of the current run, and the report before.
        self._floor = self._previous = None
        self._low = None
        self._last_mode = None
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
        if self._last_at is not None:
            gap = now - self._last_at
            if gap < 0:
                self.__init__(short_cycle_minutes=self.threshold_s / 60)
            elif gap > 180:
                self._reset_run()
            elif gap and self._state is not None:
                self._intervals.append((self._last_at, now, self._state == "running"))
        self._last_at = now
        fresh = (
            power_w is not None
            and power_at is not None
            and isfinite(power_w)
            and power_w >= 0
            and 0 <= now - power_at <= 180
            and (self._last_power_at is None or power_at >= self._last_power_at)
        )
        if fresh and power_at != self._last_power_at:
            self._last_power_at, self._last_power, self._last_mode = (
                power_at,
                power_w,
                heating,
            )
            if heating:
                self._settle(power_w)
            if heating is not None:
                bucket = self._loads if heating else self._standby
                bucket.append((power_at, power_w))
        # Never reinterpret a pre-switch report after a mode change.
        usable = fresh and heating is not None and heating == self._last_mode
        weather = heating is True and rate is not None and isfinite(rate) and rate >= 0
        inferred = None
        possible = False
        if usable:
            inferred, possible = self._power_state(
                now,
                heating,
                weather and rate > 0 and defrost is None and running is not False,
            )
        if running is not None:
            compressor, source = ("running" if running else "idle"), "sensor"
        elif inferred:
            compressor, source = inferred, "power"
        else:
            compressor, source = "uncertain", "unknown"
        self._account_cycles(compressor, now)

        if defrost is not None:
            dstate, dsource = ("active" if defrost else "inactive"), "sensor"
        elif possible:
            dstate, dsource = "possible", "power"
        elif usable and inferred and weather and humidity_known:
            dstate, dsource = "inactive", "power"
        else:
            dstate, dsource = "uncertain", "unknown"

        cutoff = now - 3600
        while self._intervals and self._intervals[0][1] <= cutoff:
            self._intervals.popleft()
        observed = active = 0.0
        for start, end, on in self._intervals:
            duration = end - max(start, cutoff)
            observed += duration
            if on:
                active += duration
        duty = active / observed if observed else None
        expected = None
        if weather and observed >= 45 * 60 and compressor != "uncertain":
            expected = duty * rate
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

    def _settle(self, power):
        """Two reports in a row settle a level, so ramps never lower it."""
        if self._previous is not None and not self._dropped(power):
            level = max(power, self._previous)
            self._floor = level if self._floor is None else min(self._floor, level)
        self._previous = power

    def _dropped(self, power):
        return self._floor is not None and power < self._floor / 2

    def _levels(self, now):
        """Learn idle power from off reports or a distinct sustained low plateau.

        Heat mode can remain enabled through compressor stops. Only accept
        two quiet periods separated by a rise to at least four times the low.
        Repeated polls of the same timestamp never constitute a plateau.
        """
        standby = [v for at, v in self._standby if now - at <= 86400]
        loads = [(at, v) for at, v in self._loads if now - at <= 86400]
        if len(loads) < 2:
            return None
        if len(standby) >= 2:
            base = median(standby)
            noise = median(abs(v - base) for v in standby)
        else:
            if self._low is not None and now - self._low[0] > 86400:
                self._low = None
            if len(loads) >= 12:
                high = sorted(v for _, v in loads)[-6]
                if high > 0:
                    self._learn_low(loads, high)
            if self._low is None or now - self._low[0] > 86400:
                return None
            base = self._low[1]
            noise = base * 0.1

        # Use the lower part of the observed operating range so high-power
        # preheating does not turn ordinary inverter modulation into a stop.
        active = sorted(v for _, v in loads if v > base + max(base * 0.5, noise * 5))
        if len(active) < 2:
            return None
        return base, active[len(active) // 4], len(standby) >= 2

    def _learn_low(self, loads, high):
        # A long spell at low inverter speed after preheating must not
        # replace a previously identified, much lower standby plateau.
        quiet = deque(maxlen=6)
        first = None
        intervening_high = 0
        for at, value in loads:
            if first is not None and value >= first * 4 and value > 0:
                intervening_high += 1
            if value > high / 4 or (quiet and at - quiet[-1][0] > 180):
                quiet.clear()
            if value > high / 4:
                continue
            quiet.append((at, value))
            if len(quiet) < 3 or at - quiet[0][0] < 60:
                continue
            values = [p for _, p in quiet]
            center = median(values)
            margin = max(center * 0.2, high * 0.005)
            if max(values) - min(values) > margin:
                continue
            if first is None or center < first - margin:
                first, intervening_high = center, 0
            elif intervening_high >= 2 and abs(first - center) <= margin:
                if self._low is None or center <= self._low[1] + margin:
                    self._low = (
                        at,
                        min(first, center, self._low[1] if self._low else center),
                    )

    def _power_state(self, now, heating, can_defrost):
        if not heating:
            return "idle", False
        levels = self._levels(now)
        if not levels:
            return None, False
        base, load, measured = levels
        ratio = (self._last_power - base) / (load - base)
        # A plateau seen only while heating may be the compressor's minimum
        # output. A stop must also fall clearly below the run it ends. Anything
        # less is ambiguous: neither a stop nor proof that it still runs.
        if (
            not measured
            and self._state != "idle"
            and ratio < 0.35
            and not self._dropped(self._last_power)
        ):
            running = self._state == "running" and ratio > 0.18
            return ("running" if running else None), False
        # A low reading alone cannot identify defrost. Limit the ambiguous
        # dip to five minutes after at least ten minutes of continuous running.
        # Another dip sooner than that is cycling: defrosts are not minutes apart.
        if ratio >= 0.35:
            if self._dip is not None:
                self._resumed = now
            self._dip = None
        elif (
            can_defrost
            and self._run_started is not None
            and now - max(self._run_started, self._resumed or 0) >= 600
        ):
            if self._dip is None:
                self._dip = now
            if now - self._dip < 300:
                return "running", True
        if ratio >= 0.35 or (self._state == "running" and ratio > 0.18):
            return "running", False
        if ratio <= 0.18 and self._last_power <= base + max(base * 0.4, load * 0.04):
            return "idle", False
        return None, False

    def _reset_run(self):
        self._state = self._run_started = self._dip = self._resumed = None
        self._start_seen = False

    def _account_cycles(self, compressor, now):
        if compressor == "uncertain":
            self._reset_run()
            return
        if self._starts is None:
            self._starts, self._short_cycles = 0, 0
        if compressor == "running" and self._run_started is None:
            self._floor = None
            self._run_started = now
            self._start_seen = self._state == "idle"
            if self._start_seen:
                self._starts += 1
        if compressor == "idle":
            if self._start_seen and now - self._run_started < self.threshold_s:
                self._short_cycles += 1
            self._reset_run()
        self._state = compressor
