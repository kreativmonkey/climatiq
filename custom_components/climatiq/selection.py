"""HA boundary for local heating combination measurements and mode changes."""

from datetime import timedelta
import hashlib
import json
import math
from statistics import linear_regression

from homeassistant.util import dt as dt_util

from . import cadence, quiet
from .core import selection
from .core.selection_history import History
from .readings import fan_window

MIN_HEAT = timedelta(minutes=30)
MIN_OFF = timedelta(minutes=15)
TRIAL_INTERVAL = timedelta(days=1)
SAVING_INTERVAL = timedelta(hours=2)


def _trend(profile):
    """Contiguous real reports: two intervals and five minutes, never poll count."""
    interval = cadence.interval(profile)
    points = cadence.run(profile["samples"], interval, cadence.bridge_s(profile) > 0)
    if points:
        window = cadence.window(profile)
        points = [p for p in points if p[0] - points[0][0] <= window]
    if not points or not cadence.covered(
        points[-1][0] - points[0][0], len(points) - 1, interval, cadence.TREND_SPAN_S
    ):
        return None, None
    ages, values = zip(*points, strict=True)
    return -3600 * linear_regression(ages, values).slope, min(values)


def _live(state):
    return (
        state is not None
        and not state.attributes.get("restored")
        and not state.attributes.get("assumed_state")
    )


def _mask(profiles):
    return sum(1 << i for i, p in enumerate(profiles) if p["mode"] == "heat")


class DeviceSelection:
    """A proposal is local to one cycle. Only completed windows survive reload."""

    def __init__(self, controller):
        self.control = controller
        self.history = History()
        self.watts = None
        self.inhibited = False
        self.key = None
        self.diagnostics = {}
        self.passive_samples = {}
        # Target and the time it was first seen, to judge whether lowering helped.
        self.targets = {}
        self.home = False
        self.outdoor = None

    def _fresh_room(self, i, profile):
        c = self.control
        sensor = c.hass.states.get(c.units[i]["temperature"])
        return bool(
            _live(sensor)
            and profile["samples"]
            and c._fresh(i)
            and not profile.get("last_known")
            and cadence.fresh(profile)
            and 5 <= profile["samples"][-1][1] <= 35
            and round(float(sensor.state), 3) == profile["samples"][-1][1]
        )

    def _ready(self, profiles):
        c = self.control
        defrost = c.entry.data.get("defrost_active")
        if (
            self.inhibited
            or not c.entry.data.get("automatic_selection")
            or (defrost and c.hass.states.is_state(defrost, "on"))
        ):
            return False
        for entity, profile in zip(c.devices, profiles, strict=True):
            device = c.hass.states.get(entity)
            if (
                not _live(device)
                or profile["mode"] not in ("heat", "off")
                or device.state != profile["mode"]
                or entity not in c.data["observed"]
            ):
                return False
        return True

    def _meter_ready(self, now):
        """watts carries the coordinator's learned meter judgement; only the
        outdoor sensor still uses a fixed report age here."""
        c = self.control
        for name, age in (("power_sensor", None), ("outdoor_temperature", 600)):
            entity = c.entry.data.get(name)
            state = c.hass.states.get(entity) if entity else None
            if (
                not _live(state)
                or state.state in ("unknown", "unavailable")
                or (
                    age is not None
                    and not 0 <= (now - state.last_reported).total_seconds() <= age
                )
            ):
                return False
        return self.watts is not None

    def observe(self, profiles, outdoor, now):
        c = self.control
        self.key = None
        self.diagnostics.clear()
        self.outdoor = outdoor
        if (
            not self._ready(profiles)
            or not self.home
            or not all(self._fresh_room(i, p) for i, p in enumerate(profiles))
            or outdoor is None
            or not self._meter_ready(now)
            or c.data["pending"]
            or c.data.get("fan_owned")
            or c.advance
            or c.advance_pending
            or any(c._paused(entity) or entity in c.restoring for entity in c.devices)
        ):
            self.history.reset()
            return False
        quiet_states = {
            u["climate"]: quiet.read(c.hass.states.get, u)
            for u in c.units
            if u.get("quiet_control")
        }
        if None in quiet_states.values():
            self.history.reset()
            return False
        # A mask has meaning only within this ordered device/sensor mapping.
        mapping = [
            (
                u["climate"],
                u["temperature"],
                p["min_c"],
                p["max_c"],
                *c.data["observed"][u["climate"]][1:],
                *([quiet_states[u["climate"]]] if u["climate"] in quiet_states else []),
            )
            for u, p in zip(c.units, profiles, strict=True)
        ]
        context = (
            mapping,
            c.entry.data["power_sensor"],
            c.entry.data["outdoor_temperature"],
            math.floor(outdoor / 3),
        )
        self.key = hashlib.sha256(json.dumps(context).encode()).hexdigest()
        signature = (c.revision, *(tuple(c.data["observed"][e]) for e in c.devices))
        data = c.data.get("selection", {})
        if not isinstance(data, dict):
            data = {}
        if self.history.observe(
            data,
            now.timestamp(),
            self.key,
            _mask(profiles),
            signature,
            tuple(p["samples"][-1][1] for p in profiles),
            self.watts,
            temperature_timestamps=tuple(
                c.hass.states.get(unit["temperature"]).last_reported.timestamp()
                for unit in c.units
            ),
        ):
            c.data["selection"] = data
            return True
        return False

    def stopped(self, entity, now, reason):
        self.control.data.setdefault("auto_stopped", {})[entity] = now.isoformat()
        self.record_stop_attempt(entity, now, reason)

    def record_stop_attempt(self, entity, now, reason):
        """Throttle both observed stops and ignored requests without claiming ownership."""
        data = self.control.data
        data["last_selection_stop"] = now.isoformat()
        if reason == "overheat":
            cycles = data.setdefault("overheat_cycles", {})
            previous = cycles.get(entity)
            hours = 2
            if previous and now - dt_util.parse_datetime(previous["stop"]) < timedelta(
                days=1
            ):
                hours = min(8, previous["hours"] * 2)
            cycles[entity] = {"stop": now.isoformat(), "hours": hours}

    def _overheat_allowed(self, entity, now, excess):
        config = self.control.entry.data
        if excess <= 1 and not fan_window(config, dt_util.as_local(now)):
            return False
        cycle = self.control.data.get("overheat_cycles", {}).get(entity)
        return (
            not cycle
            or now - dt_util.parse_datetime(cycle["stop"]) >= timedelta(days=1)
            or now - dt_util.parse_datetime(cycle.get("restart", cycle["stop"]))
            >= timedelta(hours=cycle["hours"])
        )

    def _room(self, i, profile, now):
        c = self.control
        entity = c.devices[i]
        device = c.hass.states.get(entity)
        modes = device.attributes.get("hvac_modes")
        current = profile["samples"][-1][1]
        lower, upper = profile["min_c"], profile["max_c"]
        rate, minimum = _trend(profile)
        stop = restart = False
        if (
            not profile["blocked"]
            and entity in c.entry.data["automatic_selection"]
            and entity in c.entry.data.get("automatic_heat", [])
            and isinstance(modes, (tuple, list))
            and "heat" in modes
            and "off" in modes
            and not c._paused(entity)
            and not c.heat_requested(entity)
        ):
            target, step = profile["setpoint_c"], profile["step_c"]
            low, high = profile["device_min_c"], profile["device_max_c"]
            seen, since = self.targets.get(entity, (None, now))
            if seen != target:
                since = now
            self.targets[entity] = (target, since)
            head = profile.get("head_c")
            # Lowering is futile once the target has had time to act and still
            # sits well below the band, or once control refuses to lower it.
            futile = now - since >= MIN_HEAT and (
                target <= upper - 1 or (head is not None and target <= head - 1)
            )
            midpoint = low + math.ceil(((lower + upper) / 2 - low) / step) * step
            if (
                max(16, low) <= target <= min(30, high)
                and not (target - low) % step
                and max(16, low) <= midpoint <= min(30, high, upper)
            ):
                # Prefer reducing the target. An off action must be reversible.
                stop = (
                    profile["mode"] == "heat"
                    and now - device.last_changed >= MIN_HEAT
                    and rate is not None
                    and (
                        current <= upper
                        or (
                            minimum > upper
                            and self._overheat_allowed(entity, now, current - upper)
                            and current + rate * selection.HORIZON_HOURS > upper
                            and (target - step < max(low, 16) or futile)
                        )
                    )
                )
                stamp = c.data.get("auto_stopped", {}).get(entity)
                restart = bool(
                    profile.get("allow_heat_start")
                    and stamp
                    and now - dt_util.parse_datetime(stamp) >= MIN_OFF
                    and current < midpoint
                    and (
                        rate is not None
                        or any(
                            60
                            <= age - profile["samples"][-1][0]
                            <= cadence.window(profile)
                            and temp <= lower
                            for age, temp in profile["samples"][:-1]
                        )
                    )
                )
        else:
            # Unobserved target changes must not count toward settling.
            self.targets.pop(entity, None)
        return selection.Room(
            current,
            lower,
            upper,
            rate,
            stop,
            restart,
            c.units[i]["temperature"],
            needs_passive=(
                self.passive_samples.get(entity, 24) < 24
                and self.outdoor is not None
                and current - self.outdoor >= 3
            ),
        )

    def choose(self, profiles, now):
        c = self.control
        if not self._ready(profiles):
            return None
        # A stale sibling vetoes a reduction, never the recovery of an
        # independently measured room. Keep every head on a shared probe together.
        missing = {
            c.units[i]["temperature"]
            for i, p in enumerate(profiles)
            if not self._fresh_room(i, p)
        }
        indices = [i for i, u in enumerate(c.units) if u["temperature"] not in missing]
        rooms = [self._room(i, profiles[i], now) for i in indices]
        mask = _mask([profiles[i] for i in indices])
        last = c.data.get("last_selection_stop")
        elapsed = now - dt_util.parse_datetime(last) if last else timedelta.max
        history = {}
        if not missing and self.key and self._meter_ready(now):
            data = c.data.get("selection", {})
            if isinstance(data, dict):
                history = self.history.lookup(
                    data, now.timestamp(), self.key, len(rooms)
                )
        decision = selection.choose(
            rooms, mask, history, explore=elapsed >= TRIAL_INTERVAL
        )
        if not decision:
            return None
        index, reason = decision
        index = indices[index]
        if missing and reason != "restart":
            return None
        if reason == "saving" and elapsed < SAVING_INTERVAL:
            return None
        profile = profiles[index]
        target = profile["setpoint_c"]
        if reason == "restart":
            low, step = profile["device_min_c"], profile["step_c"]
            midpoint = (profile["min_c"] + profile["max_c"]) / 2
            target = low + math.ceil((midpoint - low) / step) * step
        self.diagnostics[c.devices[index]] = reason
        return {
            "index": index,
            "from_c": profile["setpoint_c"],
            "to_c": target,
            "hvac_mode": "heat" if reason == "restart" else "off",
        }
