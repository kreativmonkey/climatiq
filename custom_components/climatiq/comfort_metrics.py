"""Local, time-weighted comfort results and paired building forecast errors."""

from collections import deque
from datetime import timedelta
import logging
from math import isfinite
from typing import NamedTuple

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .cycle import _reading
from .ha_host import HomeAssistantHost
from . import cadence

_LOGGER = logging.getLogger(__name__)
WINDOW_HOURS = 24
_WINDOW = WINDOW_HOURS * 3600
_MAX_POLL_GAP = 90
_SAVE_INTERVAL = 300


class Sample(NamedTuple):
    occupancy: str
    cold: float
    hot: float
    valid_until: float


class Interval(NamedTuple):
    start: float
    end: float
    occupancy: str
    cold: float
    hot: float


class Totals(NamedTuple):
    observed: float = 0
    within: float = 0
    cold: float = 0
    hot: float = 0
    longest_cold: float = 0

    def as_attributes(self):
        return {
            "observed_hours": round(self.observed / 3600, 3),
            "within_pct": round(100 * self.within / self.observed, 1)
            if self.observed
            else None,
            "cold_degree_hours": round(self.cold / 3600, 3) if self.observed else None,
            "hot_degree_hours": round(self.hot / 3600, 3) if self.observed else None,
            "longest_cold_minutes": round(self.longest_cold / 60, 1)
            if self.observed
            else None,
        }


def _sum_zones(totals):
    return Totals(
        observed=sum(t.observed for t in totals),
        within=sum(t.within for t in totals),
        cold=sum(t.cold for t in totals),
        hot=sum(t.hot for t in totals),
        longest_cold=max((t.longest_cold for t in totals), default=0),
    )


def _number(value):
    return type(value) in (float, int) and -1e15 < value < 1e15


class ComfortHistory:
    """Keep segments bounded by confirmed polls and by the report freshness limit."""

    def __init__(self):
        self.intervals = deque()
        self.previous = None

    def observe(self, ts, sample):
        previous = self.previous
        self.previous = (ts, sample) if sample is not None else None
        if previous is None or sample is None:
            return False
        start, last = previous
        end = min(ts, last.valid_until)
        if end <= start or ts - start > _MAX_POLL_GAP:
            return False
        interval = Interval(start, end, last.occupancy, last.cold, last.hot)
        if self.intervals:
            tail = self.intervals[-1]
            if start < tail.end:
                # A clock adjustment must never count already stored time twice.
                return False
            if tail.end == start and tail[2:] == interval[2:]:
                self.intervals[-1] = tail._replace(end=end)
                return True
        self.intervals.append(interval)
        return True

    def prune(self, now):
        while self.intervals and self.intervals[0].end <= now - _WINDOW:
            self.intervals.popleft()

    def summarize(self, now):
        totals = {"home": Totals(), "away": Totals()}
        cold_since = cold_end = None
        previous_occupancy = None
        for interval in self.intervals:
            start = max(interval.start, now - _WINDOW)
            end = min(interval.end, now)
            if start >= end:
                continue
            mode, cold, hot = interval[2:]
            if cold:
                if previous_occupancy != mode or cold_end != start:
                    cold_since = start
                cold_end = end
                streak = end - cold_since
            else:
                cold_since = cold_end = None
                streak = 0
            previous_occupancy = mode
            duration = end - start
            observed, within, cold_sum, hot_sum, longest = totals[mode]
            totals[mode] = Totals(
                observed + duration,
                within + (duration if not cold and not hot else 0),
                cold_sum + cold * duration,
                hot_sum + hot * duration,
                max(longest, streak),
            )
        return totals

    def restore(self, rows, now):
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, list) or len(row) != 5:
                continue
            start, end, mode, cold, hot = row
            if (
                not all(_number(v) for v in (start, end, cold, hot))
                or not start < end <= now
                or end <= now - _WINDOW
                or mode not in ("home", "away")
                or not 0 <= cold <= 100
                or not 0 <= hot <= 100
                or (cold and hot)
                or (self.intervals and start < self.intervals[-1].end)
            ):
                continue
            self.intervals.append(
                Interval(max(start, now - _WINDOW), end, mode, cold, hot)
            )


def comfort_metrics_store(hass, entry_id):
    return Store(
        hass,
        1,
        f"{DOMAIN}.{entry_id}.comfort_metrics",
        private=True,
        atomic_writes=True,
        serialize_in_event_loop=True,
    )


def _comfort_attributes(totals, zones):
    home, away = totals["home"], totals["away"]
    return {
        "window_hours": WINDOW_HOURS,
        "coverage_pct": round(
            100 * (home.observed + away.observed) / (_WINDOW * zones), 2
        ),
        "home": home.as_attributes(),
        "away": away.as_attributes(),
    }


def _quality(hour):
    count = hour.get("samples", 0)
    mae = hour.get("mae_c")
    persistence = hour.get("persistence_mae_c")
    if (
        type(count) is int
        and count > 0
        and _number(mae)
        and _number(persistence)
        and mae >= 0
        and persistence >= 0
    ):
        return count, mae, persistence
    return 0, 0, 0


def _quality_attributes(rows):
    samples = sum(n for n, _, _ in rows)
    return {
        "horizon_minutes": 60,
        "samples": samples,
        "mae_c": round(sum(n * mae for n, mae, _ in rows) / samples, 3)
        if samples
        else None,
        "persistence_mae_c": round(sum(n * base for n, _, base in rows) / samples, 3)
        if samples
        else None,
    }


class ComfortMetrics(DataUpdateCoordinator):
    """Derive read-only results from the controller's completed observations."""

    def __init__(self, source):
        entry = source.config_entry
        super().__init__(
            source.hass,
            _LOGGER,
            config_entry=entry,
            name=f"{entry.title} comfort metrics",
        )
        self.source = source
        self.zones = {}
        for index, unit in enumerate(entry.data["units"]):
            probe = unit["temperature"] or unit["climate"]
            self.zones.setdefault(probe, []).append(index)
        self.histories = {probe: ComfortHistory() for probe in self.zones}
        self.qualities = {}
        self.store = comfort_metrics_store(self.hass, entry.entry_id)
        self.next_save = 0.0
        self.last_observation = 0.0
        self.dirty = False

    async def async_start(self):
        try:
            saved = await self.store.async_load()
        except (HomeAssistantError, OSError, ValueError):
            _LOGGER.warning("Could not load ClimatIQ comfort metrics", exc_info=True)
            saved = None
        now = dt_util.utcnow().timestamp()
        if isinstance(saved, dict):
            for probe, history in self.histories.items():
                history.restore(saved.get(probe, []), now)
        entry = self.config_entry
        self.source.always_update = True
        entry.async_on_unload(self.source.async_add_listener(self._updated))
        entry.async_on_unload(
            async_track_time_interval(
                self.hass, self._rolling_update, timedelta(minutes=1)
            )
        )
        entry.async_on_unload(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._save)
        )
        entry.async_on_unload(self._save)
        self._updated()

    @callback
    def _rolling_update(self, now):
        ts = now.timestamp()
        if ts - self.last_observation >= 60:
            self._publish(ts)

    def _checkpoint(self):
        return {
            probe: list(history.intervals) for probe, history in self.histories.items()
        }

    async def _save(self, _event=None):
        if self.dirty:
            await self.store.async_save(self._checkpoint())
            self.dirty = False

    def _sample(self, probe, rooms, now):
        state = self.hass.states.get(probe)
        if state is None or any(
            state.attributes.get(k) for k in ("restored", "assumed_state")
        ):
            return None
        report = state.last_reported.timestamp()
        qualities = [
            r["room_sensor_quality"] for r in rooms if r.get("room_sensor_quality")
        ]
        quiet = [q["quiet_max_s"] for q in qualities if q.get("silence") == "plausible"]
        # A plausibly quiet on_change sensor keeps its last value up to its cap.
        limit = (
            quiet[0]
            if quiet
            else cadence.fresh_s(
                next((q.get("typical_interval_s") for q in qualities), None)
            )
        )
        if not 0 <= now - report <= limit:
            return None
        room_c = _reading(
            HomeAssistantHost(self.hass, None),
            probe,
            climate=probe.startswith("climate."),
        )
        if room_c is None or not 5 <= room_c <= 40:
            return None
        if any(
            room.get("room_sensor_quality", {}).get("status")
            in ("missing", "suspect", "stale", "last_known", "holding")
            or room.get("building_status") in ("error", "storage_error")
            for room in rooms
        ):
            return None
        low = max(room["min_c"] for room in rooms)
        high = min(room["max_c"] for room in rooms)
        if not isfinite(low) or not isfinite(high) or low > high:
            return None
        away = any(
            room.get("occupancy_plan", {}).get("mode") in ("away", "vacation")
            for room in rooms
        )
        return Sample(
            "away" if away else "home",
            max(0, low - room_c),
            max(0, room_c - high),
            report + limit,
        )

    @callback
    def _updated(self):
        now = dt_util.utcnow().timestamp()
        self.last_observation = now
        changed = False
        for probe, indices in self.zones.items():
            rooms = (
                [self.source.data[i] for i in indices]
                if self.source.last_update_success
                else []
            )
            sample = self._sample(probe, rooms, now) if rooms else None
            changed |= self.histories[probe].observe(now, sample)
            if rooms:
                building = rooms[0].get("building_model", {})
                if building:
                    self.qualities[probe] = _quality(
                        building.get("quality", {}).get("60", {})
                    )
        self._publish(now)
        self.dirty |= changed
        if changed and now >= self.next_save:
            self.store.async_delay_save(self._checkpoint, delay=1)
            self.next_save = now + _SAVE_INTERVAL

    def _publish(self, now):
        data = {}
        totals_by_mode = {"home": [], "away": []}
        for probe, history in self.histories.items():
            history.prune(now)
            totals = history.summarize(now)
            for mode, value in totals.items():
                totals_by_mode[mode].append(value)
            data[probe] = {
                "comfort_24h": _comfort_attributes(totals, 1),
                "building_model_60m": _quality_attributes(
                    [self.qualities.get(probe, (0, 0, 0))]
                ),
            }
        data[None] = {
            "comfort_24h": _comfort_attributes(
                {mode: _sum_zones(values) for mode, values in totals_by_mode.items()},
                len(self.zones),
            ),
            "building_model_60m": _quality_attributes(list(self.qualities.values())),
        }
        if data != self.data:
            self.async_set_updated_data(data)
