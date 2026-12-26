"""One reversible indoor fan change per outdoor system, serialized by NativeControl."""

from copy import deepcopy
from datetime import timedelta
import logging
import math

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from . import DOMAIN, cadence, fan_trials, quiet
from .api import BackendError, fan_plan, supports_report_interval, without_cadence
from .comfort import timestamp
from .fan_levels import _percent, next_level, quiet_feedback

_LOGGER = logging.getLogger(__name__)
DURATION = timedelta(minutes=15)
# MPC fan actions: a scheduled trial and a planned level. Neither stops MPC
# planning, and neither returns after the legacy 15 minutes.
MPC_ACTIONS = ("mpc", "mpc_trial")
TRIAL_DEADLINE_S = 2700
# Raises that can follow one another on the MPC path; the earliest level wins.
CHAINED = (*MPC_ACTIONS, "assist")


def _window(config, now, remaining=0):
    start, end = config.get("fan_start_hour", 8), config.get("fan_end_hour", 20)
    local = dt_util.as_local(now)
    return (
        type(start) is int
        and type(end) is int
        and 0 <= start <= local.hour < end <= 24
        and local.hour * 3600 + local.minute * 60 + local.second + remaining
        <= end * 3600
    )


def _trend(samples):
    age, value = samples[-1]
    for earlier, before in samples:
        if 60 <= earlier - age <= 900:
            return max(-1.5, min(1.5, (value - before) * 900 / (earlier - age)))
    return 0.0


def quiet_step(hass, config, unit, profile, target, now, blocked):
    """Use the same direction, comfort and time gates for every planner."""
    samples = profile["samples"]
    if (
        config.get("fan_control") is not True
        or profile["mode"] != "heat"
        or not cadence.fresh(profile)
        or not any(60 <= age - samples[-1][0] <= 900 for age, _ in samples)
    ):
        return None
    room = samples[-1][1]
    on = room >= target
    if on:
        if room < samples[-2][1] or room + _trend(samples) < target:
            return None
    elif blocked or (not _window(config, now, 900) and room >= profile["min_c"]):
        return None
    if quiet.service(hass, unit, config, on):
        return on
    return None


def _evidence(profile, explore):
    """Independently limit what the app may authorize at the HA boundary.

    About ten contiguous minutes of reports, at least two report intervals.
    """
    samples = profile["samples"]
    interval = cadence.interval(profile)
    low, high, target = (profile[k] for k in ("min_c", "max_c", "setpoint_c"))
    if (
        not cadence.fresh(profile)
        or interval is None
        or not max(16, profile["device_min_c"])
        <= target
        <= min(30, profile["device_max_c"])
        or (target - profile["device_min_c"]) % profile["step_c"]
    ):
        return False
    latest = samples[-1][0]
    values = []
    bridged = cadence.bridge_s(profile) > 0
    for count, (age, temp) in enumerate(cadence.run(samples, interval, bridged)):
        values.append(temp)
        if cadence.covered(age - latest, count, interval, cadence.STALL_SPAN_S):
            break
    else:
        return False
    if explore:
        return (
            low + 0.25 <= min(values)
            and max(values) <= min(high - 0.25, (low + high) / 2, target)
            and max(values) - min(values) <= 0.040000001
        )
    return (
        target >= high
        and max(values) < low
        and values[0] <= values[1]
        and values[0] - values[-1] <= 0.040000001
    )


def _modes(device):
    if not device or device.state != "heat":
        return None
    attrs = device.attributes
    features = attrs.get("supported_features")
    if (
        not isinstance(features, int)
        or not features & ClimateEntityFeature.FAN_MODE
        or attrs.get("assumed_state")
        or attrs.get("restored")
    ):
        return None
    return attrs.get("fan_modes")


class FanControl:
    """All state transitions occur under the parent controller's lock."""

    def __init__(self, controller):
        self.parent = controller
        self.config = controller.entry.data
        self.diagnostics = {}
        self.stable = {}
        self.targets = {}
        self.outdoor = self.watts = None
        self.inhibited = False
        self.checkpoint = 0

    @property
    def ledger(self):
        return self.parent.data.setdefault("fan_learning", {})

    def _quiet(self, entity, now, *, trial=False):
        for sensor in self.parent.hass.data.get(DOMAIN, ()):
            if (
                sensor.coordinator.config_entry is self.parent.entry
                and sensor.climate == entity
            ):
                if trial and any(
                    record.get("climate") == entity
                    and record.get("feedback") in ("too_warm", "too_cold")
                    and (at := timestamp(record.get("at"))) is not None
                    and timedelta(0) <= now - at <= timedelta(hours=1)
                    for record in sensor.comfort_records
                ):
                    return True
                return not sensor.comfort_storage_valid or quiet_feedback(
                    self.parent.entry, entity, now, records=sensor.comfort_records
                )
        return True

    def quiet_option(self, index, profile, target, now):
        entity = self.parent.devices[index]
        unit = self.parent.units[index]
        if (
            not unit.get("quiet_control")
            or self.inhibited
            or entity not in self.parent.allowed
            or self.parent._paused(entity)
            or not self.parent._fresh(index)
            or not self.parent._unused_report(index)
        ):
            return None
        active = quiet.read(self.parent.hass, unit)
        if active and _window(self.config, now, 900):
            last = self.parent.data.get("fan_assists", {}).get(entity, {})
            if last.get("retry_at", 0) > now.timestamp():
                return None
        if active is False:
            if not self._settled(entity, now):
                return None
            # Limit daytime toggling from the confirmed exit, not the later
            # assist evaluation. The fan window ends this hold immediately.
            echo = self.parent.data.get("fan_readback", {}).get(entity, {})
            if (
                _window(self.config, now)
                and echo.get("action") == "quiet_off"
                and echo.get("result") == "confirmed"
                and (at := timestamp(echo.get("at"))) is not None
                and now - at < timedelta(minutes=30)
            ):
                return None
        return quiet_step(
            self.parent.hass,
            self.config,
            unit,
            profile,
            target,
            now,
            self._quiet(entity, now),
        )

    def _returnable(self, entity, target, current):
        """Hand back to an adjacent lower level, or to any lower explicit level
        after chained planned raises."""
        if self._next(entity, target) == current:
            return True
        owned = self.parent.data.get("fan_owned") or {}
        low, high = _percent(target), _percent(current)
        modes = _modes(self.parent.hass.states.get(entity)) or ()
        return (
            owned.get("entity") == entity
            and owned.get("action") in CHAINED
            and owned.get("before") == target
            and low is not None
            and high is not None
            and low < high
            and target in modes
            and current in modes
        )

    def _next(self, entity, current):
        unit = self.parent.units[self.parent.devices.index(entity)]
        if (
            unit.get("quiet_control")
            and quiet.read(self.parent.hass, unit) is not False
        ):
            return None
        return next_level(
            _modes(self.parent.hass.states.get(entity)),
            current,
            self.config.get("fan_max_percent", 40),
            self.config.get("fan_min_percent", 20),
        )

    def observe(self, entity, settings, pending, confirmed, now):
        """Acknowledge a single exact echo. Never fight a user or an uncertain write."""
        data = self.parent.data
        stamp = now.timestamp()
        self.stable.pop(entity, None)
        owned = data.get("fan_owned")
        prior = owned
        if (
            owned
            and owned["entity"] == entity
            and owned["action"] in MPC_ACTIONS
            and confirmed
            and pending
            and "fan" not in pending
            and settings
            and settings[2] == owned["settings"][2]
        ):
            # The planner moved the setpoint of a unit whose fan it set.
            owned["settings"] = settings.copy()
        elif owned and owned["entity"] == entity:
            data.pop("fan_owned")
            if (
                confirmed
                and pending
                and pending.get("fan", {}).get("action") == "return"
            ):
                if owned["action"] == "explore":
                    fan_trials.restore(self.ledger, stamp)
                _LOGGER.info("Fan restored on %s", entity)
            elif owned["action"] == "explore":
                fan_trials.abort(self.ledger, stamp, "interference")
                fan_trials.restore(self.ledger, stamp)
        if not pending or "fan" not in pending:
            return
        step = pending["fan"]
        data.setdefault("fan_readback", {})[entity] = {
            "action": step["action"],
            "result": "confirmed" if confirmed else "unconfirmed",
            "requested": pending["settings"][2],
            "observed": settings[2] if settings else None,
            "at": now.isoformat(),
        }
        if "quiet" in step:
            unit = self.parent.units[self.parent.devices.index(entity)]
            data["fan_readback"][entity].update(
                requested=step["quiet"], observed=quiet.read(self.parent.hass, unit)
            )
            if confirmed:
                if unit["quiet_control"]["kind"] in ("preset", "switch"):
                    data["fan_readback"][entity]["fan_until"] = pending["expires"]
                if "assist_room_c" in step:
                    # Use the long cooldown until the measured result is known.
                    data.setdefault("fan_assists", {})[entity] = {
                        "from": "quiet",
                        "to": settings[2],
                        "at": now.isoformat(),
                        "start_c": step["assist_room_c"],
                        "retry_at": stamp + 21600,
                    }
            return
        if not confirmed:
            if step["action"] == "explore":
                fan_trials.abort(self.ledger, stamp, "unconfirmed")
                fan_trials.restore(self.ledger, stamp)
            _LOGGER.warning(
                "Fan command unconfirmed on %s, handing back control", entity
            )
            return
        if step["action"] not in ("return", "quieter"):
            data["fan_owned"] = {
                **step,
                "entity": entity,
                "settings": settings.copy(),
                "at": stamp,
            }
            if (
                step["action"] in CHAINED
                and prior
                and prior["entity"] == entity
                and prior["action"] in CHAINED
            ):
                # Chained raises on the MPC path hand back to the user's level.
                data["fan_owned"]["before"] = prior["before"]
            _LOGGER.info(
                "Fan %s confirmed on %s at %s", step["action"], entity, settings[2]
            )

    async def issue_quiet(self, index, on, profile, comfort_target, now, snapshot):
        if self.quiet_option(index, profile, comfort_target, now) is not on:
            return
        entity = self.parent.devices[index]
        step = {"action": "quiet_on" if on else "quiet_off", "quiet": on}
        if not on and _window(self.config, now, 900):
            step["assist_room_c"] = profile["samples"][-1][1]
        await self._issue(entity, None, step, now, snapshot, profile, comfort_target)

    async def _issue(
        self, entity, target, step, now, snapshot, profile=None, comfort_target=None
    ):
        parent = self.parent
        data = parent.data
        index = parent.devices.index(entity)
        returning = step["action"] == "return"
        quieter = step["action"] == "quieter"
        settings = data["observed"][entity].copy()
        original = settings[2]
        if "quiet" in step:
            call = quiet.service(
                parent.hass, parent.units[index], self.config, step["quiet"]
            )
            if not call:
                return
            if "preset_mode" in call[2]:
                step["preset_mode"] = call[2]["preset_mode"]
            if "fan_mode" in call[2]:
                settings[2] = call[2]["fan_mode"]
        else:
            settings[2] = target
            call = (
                "climate",
                "set_fan_mode",
                {"entity_id": entity, "fan_mode": target},
            )
        issued = dt_util.utcnow()
        if step["action"] == "explore":
            # Reserve from the request, including the time spent waiting for the echo.
            if not fan_trials.ready(self.ledger, step["key"], issued.timestamp()):
                return
            # Persist the reservation with pending so a restart cannot lose it.
            # Keep the original ledger until the final preflight succeeds.
            prior_ledger = self.ledger
            data["fan_learning"] = deepcopy(prior_ledger)
            fan_trials.start(self.ledger, step["key"], issued.timestamp())
        previous = data["next_at"]
        data["pending"] = {
            "entity": entity,
            "settings": settings,
            "fan": step,
            "expires": (issued + timedelta(seconds=90)).isoformat(),
        }
        if not returning:
            data["next_at"] = (issued + DURATION).isoformat()
        await parent._save()
        check = dt_util.utcnow()
        if (
            not parent.running
            or not parent._compatible()
            or snapshot != parent.snapshot()
            or parent._paused(entity)
            or check - now > timedelta(seconds=10)
            or (
                self.quiet_option(index, profile, comfort_target, check)
                is not step["quiet"]
                if "quiet" in step
                else not returning
                and (
                    not parent._fresh(index)
                    or (
                        not quieter
                        and self._quiet(
                            entity, check, trial=step["action"] == "explore"
                        )
                    )
                    or (
                        not quieter
                        and not _window(
                            self.config,
                            check,
                            1800 if step["action"] in ("explore", "mpc_trial") else 900,
                        )
                    )
                    or (
                        self._next(entity, target) != original
                        if quieter
                        else self._next(entity, original) != target
                    )
                )
            )
            or (returning and not self._returnable(entity, target, original))
        ):
            if step["action"] == "explore":
                data["fan_learning"] = prior_ledger
            data["pending"] = None
            data["next_at"] = previous
            await parent._save()
            return
        self.diagnostics[entity]["reason"] = "requested_" + step["action"]
        try:
            await parent.hass.services.async_call(
                *call,
                blocking=True,
            )
        except HomeAssistantError:
            _LOGGER.warning("Fan call failed, waiting for device readback")

    def _trial_key(self, entity, before, after, profile):
        if self.watts is None or self.watts <= 0:
            return None
        return self._assist_key(entity, before, after, profile)

    def _assist_key(self, entity, before, after, profile):
        if self.outdoor is None:
            return None
        return f"{entity}:{before}>{after}:{math.floor(self.outdoor / 5)}:{profile['setpoint_c']:g}"

    def _eligible(self, index, profile, now):
        parent = self.parent
        entity = parent.devices[index]
        if profile["mode"] != "heat":
            return "not_heating"
        if entity in parent.last_known and not parent._paused(entity):
            return "waiting_for_report"
        if entity in parent.holding and not parent._paused(entity):
            return "holding"
        if parent._paused(entity) or entity not in parent.allowed:
            return "blocked"
        if self.inhibited:
            return "plant_inhibited"
        unit = parent.units[index]
        active = quiet.read(parent.hass, unit)
        if unit.get("quiet_control") and active is None:
            return "quiet_unavailable"
        if not _window(self.config, now, 900) and not (
            active
            and profile["samples"]
            and profile["samples"][-1][1] < profile["min_c"]
        ):
            return "quiet_hours"
        if self._quiet(entity, now):
            return "quiet_feedback"
        settings = parent.data["observed"][entity]
        if not active and not self._next(entity, settings[2]):
            return "no_adjacent_level"
        return "observing" if self._settled(entity, now) else "stabilizing"

    def _settled(self, entity, now):
        settings = self.parent.data["observed"][entity]
        previous, start = self.stable.setdefault(entity, (settings, now))
        if previous != settings:
            self.stable[entity] = (settings, now)
            return False
        return now - start >= DURATION

    async def _account(self, profiles, now, command, owned):
        """One heated head isolates the effect at the shared plant meter."""
        parent = self.parent
        active = [i for i, p in enumerate(profiles) if p["mode"] == "heat"]
        stamp = now.timestamp()
        key = room = None
        if (
            len(active) == 1
            and self.config.get("fan_exploration") is True
            # MPC schedules its own trials while it controls the system.
            and not parent.mpc
            and not self.inhibited
            and not command
            and not parent.advance
            and not any(
                other.get("allow_heat_start")
                and other["samples"]
                and other["samples"][-1][1] < other["min_c"]
                for other in profiles
            )
            and not any(parent._paused(e) for e in parent.devices)
            and _window(self.config, now)
        ):
            i = active[0]
            entity = parent.devices[i]
            p = profiles[i]
            if (
                entity in parent.allowed
                and parent._fresh(i)
                and not self._quiet(entity, now, trial=True)
                and p["min_c"] + 0.1 <= p["samples"][-1][1] <= p["max_c"] - 0.1
            ):
                room = p["samples"][-1][1]
                before = (
                    owned["before"] if owned else parent.data["observed"][entity][2]
                )
                after = self._next(entity, before)
                if after and (not owned or owned["action"] == "explore"):
                    key = self._trial_key(entity, before, after, p)
        ledger = self.ledger
        previous = ledger.get("phase", "idle")
        last = ledger.get("last")
        duplicate = key and last and key == last["key"] and last["point"][0] == stamp
        if not duplicate and (key or last or ledger.get("trial")):
            fan_trials.tick(ledger, stamp, key, room, self.watts, self.outdoor)
        summary = fan_trials.status(ledger, key)
        if previous != summary["phase"] or (key and stamp - self.checkpoint >= 300):
            await parent._save()
            self.checkpoint = stamp
        return key, summary

    async def _manage(self, owned, profiles, command, now, snapshot, summary):
        parent = self.parent
        entity = owned["entity"]
        if entity not in parent.devices:
            return False
        i = parent.devices.index(entity)
        p = profiles[i]
        info = self.diagnostics[entity]
        info["reason"] = owned["action"]
        age = now.timestamp() - owned["at"]
        fresh = entity in parent.allowed and parent._fresh(i)
        room = p["samples"][-1][1] if fresh else None
        explore = owned["action"] == "explore"
        planned = owned["action"] in MPC_ACTIONS
        deadline = (
            TRIAL_DEADLINE_S
            if owned["action"] == "mpc_trial"
            else None
            if planned
            else 900
        )
        recovery = owned.get("mpc_target_c")
        if (
            type(recovery) not in (int, float)
            or not p["min_c"] <= recovery <= p["max_c"]
        ):
            recovery = p["min_c"]
        returning = (
            age < 0
            or (deadline is not None and age >= deadline)
            or (
                not fresh
                and (
                    explore
                    or planned
                    or (
                        entity not in parent.holding and entity not in parent.last_known
                    )
                    or any(p["mode"] == "other" for p in profiles)
                )
            )
            or self.inhibited
            or self._quiet(entity, now)
            or not _window(self.config, now)
            or (explore and summary["phase"] != "probe")
            or (not explore and not planned and fresh and room >= recovery)
            or (bool(command) and not planned)
        )
        if not returning:
            return True
        if (
            parent._paused(entity)
            or entity in parent.restoring
            or parent.data["observed"].get(entity) != owned["settings"]
            or not self._returnable(entity, owned["before"], owned["settings"][2])
        ):
            info["reason"] = "return_blocked"
            return False
        if not explore and not planned:
            self._record_assist(
                entity,
                owned["before"],
                owned["settings"][2],
                owned["room_c"],
                room,
                age,
                now,
            )
        await self._issue(entity, owned["before"], {"action": "return"}, now, snapshot)
        return True

    async def manage_mpc(self, profiles, now, snapshot):
        """Hand back an MPC-owned fan on noise, fan hours, faults or a trial deadline.

        Returns True when a return was requested.
        """
        data = self.parent.data
        owned = data.get("fan_owned")
        if (
            self.config.get("fan_control") is not True
            or not owned
            or owned["action"] not in MPC_ACTIONS
            or data["pending"]
        ):
            return False
        self.diagnostics.setdefault(owned["entity"], {})
        await self._manage(owned, profiles, None, now, snapshot, {"phase": None})
        return data["pending"] is not None

    def _record_assist(self, entity, before, after, start_c, room, age, now):
        gain = round(room - start_c, 3) if room is not None else None
        useful = gain is not None and gain >= 0.05
        self.parent.data.setdefault("fan_assists", {})[entity] = {
            "gain_c": gain,
            "from": before,
            "to": after,
            "duration_s": round(age),
            "at": now.isoformat(),
            "retry_at": now.timestamp() + (3600 if useful else 21600),
        }

    def finish_quiet_assists(self, profiles, now):
        """Measure quiet exits without forcing quiet back on in a cold room."""
        changed = False
        for i, entity in enumerate(self.parent.devices):
            last = self.parent.data.get("fan_assists", {}).get(entity, {})
            if "start_c" not in last:
                continue
            p = profiles[i]
            start = timestamp(last.get("at"))
            age = (now - start).total_seconds() if start else 0
            fresh = (
                p["samples"]
                and self.parent._fresh(i)
                and not self.parent._paused(entity)
                and p["mode"] == "heat"
            )
            room = p["samples"][-1][1] if fresh else None
            if room is not None and room < p["min_c"] and 0 <= age < 900:
                continue
            self._record_assist(
                entity, "quiet", last["to"], last["start_c"], room, age, now
            )
            changed = True
        return changed

    async def cycle(
        self, profiles, now, snapshot, command, waiting, priority, *, explore_only=False
    ):
        parent = self.parent
        if self.config.get("fan_control") is not True:
            return False
        data = parent.data
        owned = data.get("fan_owned")
        self.diagnostics = {}
        for i, entity in enumerate(parent.devices):
            reason = self._eligible(i, profiles[i], now)
            if reason not in (
                "stabilizing",
                "observing",
                "holding",
                "waiting_for_report",
            ) and not (
                parent.units[i].get("quiet_control")
                and reason in ("quiet_hours", "quiet_feedback", "no_adjacent_level")
            ):
                self.stable.pop(entity, None)
            self.diagnostics[entity] = {
                "reason": reason,
                "min_percent": self.config.get("fan_min_percent", 20),
                "max_percent": self.config.get("fan_max_percent", 40),
                "start_hour": self.config.get("fan_start_hour", 8),
                "end_hour": self.config.get("fan_end_hour", 20),
                "exploration": self.config.get("fan_exploration") is True,
                "readback": data.get("fan_readback", {}).get(entity),
                "last_assist": data.get("fan_assists", {}).get(entity),
            }
        if data["pending"]:
            return False
        key, summary = await self._account(profiles, now, command, owned)
        recent = summary.pop("recent")
        for entity, info in self.diagnostics.items():
            info["learning"] = {
                **summary,
                "recent": [
                    item for item in recent if item["key"].startswith(entity + ":")
                ],
            }
        if owned:
            return await self._manage(owned, profiles, command, now, snapshot, summary)
        if waiting or priority or parent.advance or parent.advance_pending:
            return False
        offers = []
        decrease = None
        for i, entity in enumerate(parent.devices):
            info = self.diagnostics[entity]
            p = profiles[i]
            comfort = self.targets.get(entity, (p["min_c"] + p["max_c"]) / 2)
            on = None if explore_only else self.quiet_option(i, p, comfort, now)
            if on and not command and decrease is None:
                decrease = (i, True, p, comfort, now, snapshot)
            if info["reason"] != "observing":
                continue
            room = p["samples"][-1][1]
            if command and (
                command["index"] != i
                or "hvac_mode" in command
                or command["to_c"] <= command["from_c"]
            ):
                continue
            before = data["observed"][entity][2]
            if on is False:
                if command and room < p["min_c"]:
                    # Do not consume the shared slot ahead of a heating raise.
                    return False
                # The night exception protects the lower limit. During fan
                # hours the app must approve a normal stalled-room assist.
                if not _window(self.config, now, 900):
                    await self.issue_quiet(i, False, p, comfort, now, snapshot)
                    return True
                if (
                    _evidence(p, False)
                    and (info["last_assist"] or {}).get("retry_at", 0)
                    <= now.timestamp()
                ):
                    offers.append((room - p["min_c"], i, True, False, before, None))
                continue
            target = self._next(entity, before)
            if not target:
                info["reason"] = "no_adjacent_level"
                continue
            cooldown = (info["last_assist"] or {}).get("retry_at", 0) > now.timestamp()
            context = self._assist_key(entity, before, target, p)
            if context is None:
                # Missing weather cannot rule out any previously harmful bin.
                prefix = f"{entity}:{before}>{target}:"
                suffix = f":{p['setpoint_c']:g}"
                negative = any(
                    candidate.startswith(prefix)
                    and candidate.endswith(suffix)
                    and evidence["result"] == "negative"
                    for candidate, evidence in self.ledger["evidence"].items()
                )
            else:
                negative = (
                    fan_trials.status(self.ledger, context)["last_result"] == "negative"
                )
            if cooldown or negative:
                info["reason"] = "cooldown" if cooldown else "negative_trial"
                continue
            assist = not explore_only and _evidence(p, False)
            explore = bool(
                not command
                and key
                and key == context
                and _window(self.config, now, 1800)
                and _evidence(p, True)
                and fan_trials.ready(self.ledger, key, now.timestamp())
            )
            if assist or explore:
                offers.append((room - p["min_c"], i, assist, explore, before, target))
        if not offers:
            if decrease:
                await self.issue_quiet(*decrease)
                return True
            return False
        _, i, assist, explore, before, target = min(offers)
        entity = parent.devices[i]
        payload = {
            k: profiles[i][k] for k in ("min_c", "max_c", "setpoint_c", "samples")
        }
        # The fan planner accepts the last hour only; a bridged report can be older.
        payload["samples"] = [pair for pair in payload["samples"] if pair[0] <= 3600]
        payload.update(assist=assist, explore=explore)
        try:
            if await supports_report_interval(parent.hass, self.config["url"]):
                payload["report_interval_s"] = cadence.interval(profiles[i])
                if profiles[i].get("silence") == "plausible":
                    payload["silence"] = "plausible"
            elif profiles[i].get("silence") == "plausible":
                payload["samples"] = without_cadence(profiles[i])["samples"]
            action = await fan_plan(parent.hass, self.config["url"], payload)
        except BackendError:
            self.diagnostics[entity]["reason"] = "planner_unavailable"
            return False
        if action == "hold":
            return False
        if target is None:
            p = profiles[i]
            comfort = self.targets.get(entity, (p["min_c"] + p["max_c"]) / 2)
            await self.issue_quiet(i, False, p, comfort, now, snapshot)
            return True
        step = {
            "action": action,
            "before": before,
            "room_c": payload["samples"][-1][1],
            "key": key,
        }
        await self._issue(entity, target, step, now, snapshot)
        return True
