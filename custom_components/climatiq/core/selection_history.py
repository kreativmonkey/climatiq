"""Local observations of heating combinations under matched conditions."""

from dataclasses import dataclass
from math import isfinite

from .selection import Stats

WINDOW_SECONDS = 600
MAX_GAP_SECONDS = 75
MAX_WINDOWS = 12
MAX_BUCKETS = 64
MAX_AGE_SECONDS = 14 * 24 * 3600


def _finite(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _windows(raw, now, count=None):
    if not isinstance(raw, list) or len(raw) > MAX_WINDOWS:
        return []
    windows = []
    previous_end = None
    for sample in raw:
        if not isinstance(sample, list) or len(sample) != 4:
            return []
        end, duration, watts, rates = sample
        if (
            not all(_finite(value) for value in (end, duration, watts))
            or not 0 <= end <= now
            or not WINDOW_SECONDS <= duration <= WINDOW_SECONDS + MAX_GAP_SECONDS
            or watts < 0
            or not isinstance(rates, list)
            or not rates
            or (count is not None and len(rates) != count)
            or not all(_finite(rate) for rate in rates)
            or (previous_end is not None and end - duration < previous_end - 1e-6)
        ):
            return []
        previous_end = end
        if now - end <= MAX_AGE_SECONDS:
            windows.append(sample)
    return windows


def _buckets(data, now):
    raw = data.get("buckets") if isinstance(data, dict) else None
    if not isinstance(raw, list) or len(raw) > MAX_BUCKETS:
        return {}
    buckets = {}
    seen = set()
    for bucket in raw:
        if not isinstance(bucket, dict):
            return {}
        key, mask = bucket.get("key"), bucket.get("mask")
        if not isinstance(key, str) or not key or type(mask) is not int or mask < 0:
            return {}
        identity = key, mask
        if identity in seen:
            return {}
        seen.add(identity)
        if windows := _windows(bucket.get("windows"), now):
            buckets[identity] = windows
    return buckets


@dataclass
class _Drift:
    """Centered online least squares with constant storage per room."""

    origin: float
    last: float
    mean_temperature: float
    count: int = 1
    mean_time: float = 0.0
    time_variance: float = 0.0
    covariance: float = 0.0

    def add(self, timestamp, temperature):
        if timestamp <= self.last:
            return
        self.last = timestamp
        self.count += 1
        elapsed = (timestamp - self.origin) / 3600
        time_delta = elapsed - self.mean_time
        self.mean_time += time_delta / self.count
        self.mean_temperature += (temperature - self.mean_temperature) / self.count
        self.time_variance += time_delta * (elapsed - self.mean_time)
        self.covariance += time_delta * (temperature - self.mean_temperature)

    def rate(self):
        if self.time_variance > 0:
            return self.covariance / self.time_variance
        return None


class History:
    """Collect nonoverlapping windows and compare only recent matched evidence."""

    def __init__(self):
        self.reset()

    def reset(self):
        """Discard the transient window without changing persisted history."""
        self._identity = None
        self._start = 0.0
        self._drifts: list[_Drift | None] = []
        self._last = 0.0
        self._last_watts = 0.0
        self._mean_watts = 0.0

    def _add_temperatures(self, timestamps, temperatures):
        for index, (stamp, temperature) in enumerate(
            zip(timestamps, temperatures, strict=True)
        ):
            if stamp < self._start:
                continue
            drift = self._drifts[index]
            if drift is None:
                self._drifts[index] = _Drift(stamp, stamp, temperature)
            else:
                drift.add(stamp, temperature)

    def observe(
        self,
        data,
        now,
        key,
        mask,
        signature,
        temperatures,
        watts,
        *,
        temperature_timestamps=None,
    ):
        """Add fresh power and timestamped temperatures to the current window."""
        if (
            not isinstance(data, dict)
            or not _finite(now)
            or now < 0
            or not isinstance(key, str)
            or not key
            or not isinstance(signature, tuple)
            or not isinstance(temperatures, tuple)
            or not temperatures
            or not all(_finite(value) for value in temperatures)
            or type(mask) is not int
            or mask < 0
            or mask.bit_length() > len(temperatures)
            or not _finite(watts)
            or watts < 0
        ):
            self.reset()
            return False

        if temperature_timestamps is None:
            temperature_timestamps = (now,) * len(temperatures)
        if (
            not isinstance(temperature_timestamps, tuple)
            or len(temperature_timestamps) != len(temperatures)
            or not all(
                _finite(stamp) and 0 <= stamp <= now for stamp in temperature_timestamps
            )
        ):
            self.reset()
            return False

        identity = key, mask, signature, len(temperatures)
        gap = now - self._last
        if identity == self._identity and gap == 0:
            return False
        if identity != self._identity or not 0 < gap <= MAX_GAP_SECONDS:
            self._identity = identity
            self._start = self._last = now
            self._drifts = [None] * len(temperatures)
            self._add_temperatures(temperature_timestamps, temperatures)
            self._last_watts = watts
            self._mean_watts = 0.0
            return False

        duration = now - self._start
        weight = gap / duration
        interval_watts = self._last_watts / 2 + watts / 2
        self._mean_watts += (interval_watts - self._mean_watts) * weight
        self._last = now
        self._last_watts = watts
        self._add_temperatures(temperature_timestamps, temperatures)
        if duration < WINDOW_SECONDS:
            return False

        rates = [drift.rate() if drift is not None else None for drift in self._drifts]
        mean_watts = self._mean_watts
        self._start = now
        self._drifts = [None] * len(temperatures)
        self._add_temperatures(temperature_timestamps, temperatures)
        self._mean_watts = 0.0
        if not all(_finite(value) for value in (mean_watts, *rates)):
            return False

        buckets = _buckets(data, now)
        bucket_key = key, mask
        windows = _windows(buckets.pop(bucket_key, []), now, len(temperatures))
        first = now - duration
        if windows and windows[-1][0] > first + 1e-6:
            return False
        buckets[bucket_key] = [*windows, [now, duration, mean_watts, rates]][
            -MAX_WINDOWS:
        ]
        latest = sorted(
            buckets.items(), key=lambda bucket: bucket[1][-1][0], reverse=True
        )[:MAX_BUCKETS]
        data["buckets"] = [
            {"key": stored_key, "mask": stored_mask, "windows": windows}
            for (stored_key, stored_mask), windows in latest
        ]
        return True

    def lookup(self, data, now, key, count) -> dict[int, Stats]:
        """Aggregate duration-weighted power and room drift for matching masks."""
        if not _finite(now) or now < 0 or type(count) is not int or count < 1:
            return {}
        result = {}
        for (stored_key, mask), windows in _buckets(data, now).items():
            if stored_key != key or mask.bit_length() > count:
                continue
            windows = _windows(windows, now, count)
            if not windows:
                continue
            duration = sum(window[1] for window in windows)
            watts = sum(window[2] * (window[1] / duration) for window in windows)
            rates = tuple(
                sum(window[3][index] * (window[1] / duration) for window in windows)
                for index in range(count)
            )
            if all(_finite(value) for value in (watts, *rates)):
                result[mask] = Stats(duration / 60, watts, rates)
        return result
