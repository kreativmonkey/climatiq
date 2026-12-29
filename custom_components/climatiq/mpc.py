"""Predictive heating behind a host port. The native relay remains the sole writer."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
import logging
from math import isfinite
from statistics import mean

from . import cadence, fan_trials, mpc_forecast, quiet, run_history
from .core import (
    activity,
    device_response,
    fan_feedback,
    fan_response,
    mpc_learning,
    mpc_policy,
    response_score,
    run_response,
)
from .economic_slots import slots
from .fan_levels import _percent
from .quality import _activity
from .readings import BUCKET_HOURS, _modes, _read_seed, _trend, fan_window
from .run_control import RunControl

_LOGGER = logging.getLogger(__name__)


def _price_window(raw, config, now, meter):
    fixed = config.get("fixed_eur_kwh")
    if type(fixed) not in (int, float) or not 0 <= fixed <= 5:
        fixed = None
    variable = any(
        config.get(key)
        for key in ("price_entity", "pv_entity", "pv_tomorrow_entity", "surplus_entity")
    )
    enabled = config.get("economic_control") is True
    window = slots(
        raw or {},
        {**config, "fixed_eur_kwh": fixed},
        now,
        ac_power_w=meter.get("power_w") if meter.get("power_fresh") else None,
        allow_unpriced=True,
        horizon=mpc_policy.DAY,
        interpolate_weather=True,
    )
    known = [s["price"] for s in window if s["price"] is not None]
    fallback = (
        mean(known)
        if known
        else fixed
        if fixed is not None
        else mpc_policy.NOMINAL_EUR_KWH
    )
    for slot in window:
        if not variable or not enabled:
            slot["flat"] = True
        if variable and not enabled:
            slot.update(price=fallback, solar_kw=0, ranking_only=True)
        elif slot["price"] is None:
            slot.update(price=fallback, ranking_only=True)
    return window


def sources(config):
    """Tariff and comfort changes do not invalidate the physical plant model."""
    return {
        "rooms": {u["climate"]: u["temperature"] for u in config["units"]},
        "power": config.get("power_sensor"),
        "outdoor": config.get("outdoor_temperature"),
    }


def _verified(state):
    return state and not any(
        state.attributes.get(k) for k in ("restored", "assumed_state")
    )


def _level(label):
    pct = _percent(label)
    return int(pct) if pct and int(pct) == pct else 0


def _fan_choices(native, i, p, u, now):
    """Adjacent fan levels. A raise with a proven effect is a planned level;
    otherwise the conventional assist applies, exactly as without fan learning.
    """
    entity = u["entity"]
    fan = native.fan
    if (
        fan.config.get("fan_control") is not True
        or not u["fan"]
        or fan.inhibited
        or u.get("locked")
    ):
        return {}
    current = native.data["observed"][entity][2]
    choices = {}
    mpc = getattr(native, "mpc", None)
    target = fan._next(entity, current)
    eligible = fan._eligible(i, p, now) in ("stabilizing", "observing")
    if (
        target
        and _level(target)
        and _level(current)
        and mpc is not None
        and eligible
        and fan_response.effect(
            mpc.fan_response,
            entity,
            _level(current),
            _level(target),
            mpc.inputs[1] if mpc.inputs else None,
        )
    ):
        choices[_level(target)] = target
        u["fan_proven"] = [_level(target)]
    elif u["room_c"] < u["target_c"] and eligible:
        last = native.data.get("fan_assists", {}).get(entity, {})
        if target and _level(target) and now.timestamp() >= last.get("retry_at", 0):
            key = fan._trial_key(entity, current, target, p)
            # Trial metering expires after 75 s, earlier than the MPC meter.
            # Still honor negative evidence throughout the five-minute window.
            if key is None and fan.outdoor is not None:
                key = f"{entity}:{current}>{target}:{int(fan.outdoor // 5)}:{p['setpoint_c']:g}"
            if fan_trials.status(fan.ledger, key)["last_result"] != "negative":
                choices[_level(target)] = target
    owned = native.data.get("fan_owned") or {}
    # A planned level stays until the planner lowers it again.
    planned = owned.get("entity") == entity and owned.get("action") == "mpc"
    if planned or u["target_c"] <= u["room_c"] <= u["max_c"] + 0.3:
        for label in _modes(native.host.state(entity)) or ():
            if _level(label) and fan._next(entity, label) == current:
                choices[_level(label)] = label
    return choices


def _can_lower(setpoint, head, theta):
    """Keep the setpoint within 1 K below where the unit starts heating.

    Without a validated response that point is the unit's own reading.
    Otherwise it is the reading plus the learned threshold.
    """
    return head is None or setpoint > head + (theta or 0) - 1


def _setpoint_options(u, p, can_lower, economic, targets, ceiling=None):
    """Adjacent device steps plus validated response targets on the device grid.

    Returns the options and the response targets among them by name. With
    a validated response, raising stops at the highest trained setting.
    """
    room, target, middle, step = (
        u["room_c"],
        u["setpoint_c"],
        u["target_c"],
        p["step_c"],
    )
    low, high = max(16, p["device_min_c"]), min(30, p["device_max_c"])
    values = []
    if (
        can_lower
        and room >= middle
        and room + u["trend"] >= middle
        and target - step >= low
    ):
        values.append(target - step)
    if ceiling is not None:
        high = min(high, ceiling)
    if (room < middle or (room == middle and economic)) and target + step <= high:
        values.append(target + step)
    # The setpoint is an actuator across the device range. The planner weighs
    # every learned target, but lowering still respects the heating limit.
    for value in targets.values():
        if value not in values and value != target and (value > target or can_lower):
            values.append(value)
    offered = {k: v for k, v in targets.items() if v in values}
    return [{"setpoint_c": value} for value in values], offered


def _options(native, i, p, u, now, command, learned=None):
    """Bound even a faulty plan to one reversible, authorized device step."""
    if (
        u.get("locked")
        or p["blocked"]
        or p["mode"] != "heat"
        or not u["fresh"]
        or not native._fresh(i)
        or not native._unused_report(i)
        or (command and "hvac_mode" in command)
    ):
        return {}
    room = u["room_c"]
    target, step = u["setpoint_c"], p["step_c"]
    if (
        step not in (0.5, 1)
        or not max(16, p["device_min_c"]) <= target <= min(30, p["device_max_c"])
        or (target - p["device_min_c"]) % step
    ):
        return {}
    # Use two real reports before adding any discretion beyond the normal relay.
    if not any(60 <= age - p["samples"][-1][0] <= 900 for age, _ in p["samples"]):
        return {}
    learned = learned or {}
    entity = u["entity"]
    try:
        theta = device_response.threshold(learned, entity)
    except Exception:
        _LOGGER.debug("Ignoring device response threshold", exc_info=True)
        theta = None
    try:
        raise_to = device_response.ceiling(learned, entity, room, u["fan"])
    except Exception:
        _LOGGER.debug("Ignoring device response ceiling", exc_info=True)
        raise_to = None
    can_lower = _can_lower(target, p.get("head_c"), theta)
    head = p.get("head_c")
    u.update(
        adjustable=not command,
        lower_above_c=None if head is None else head + (theta or 0) - 1,
        raise_to_c=raise_to,
    )
    if command and command["index"] == i:
        if command["to_c"] >= target or can_lower:
            u["options"].append({"setpoint_c": command["to_c"]})
    else:
        try:
            targets = device_response.targets(
                learned,
                entity,
                room,
                u["fan"],
                low=max(16, p["device_min_c"]),
                high=min(30, p["device_max_c"]),
                step=step,
                origin=p["device_min_c"],
            )
            limit = device_response.ceiling(learned, entity, room, u["fan"])
        except Exception:
            _LOGGER.debug("Ignoring device response targets", exc_info=True)
            targets, limit = {}, None
        economic = (
            room == u["target_c"] and native.entry.data.get("economic_control") is True
        )
        options, offered = _setpoint_options(u, p, can_lower, economic, targets, limit)
        u["options"].extend(options)
        if offered:
            u["response_targets"] = offered
    if "quiet" in u:
        option = native.fan.quiet_option(i, p, u["target_c"], now)
        if option is not None:
            u["options"].append({"quiet": option})
        if u["quiet"] is not False:
            return {}
    labels = _fan_choices(native, i, p, u, now)
    u["options"].extend({"fan": v} for v in labels)
    return labels


def _target_used(frame, index, change):
    """Name the learned response target behind a setpoint jump, if any."""
    if index is None or "setpoint_c" not in change:
        return {}
    targets = frame["units"][index].get("response_targets") or {}
    names = [k for k, v in targets.items() if v == change["setpoint_c"]]
    return {"response_target": names[0]} if names else {}


def _room_plans(frame, plan, responses=None):
    """Replay the winning joint path. Each move precedes its temperature endpoint.

    With learned responses, add each step's drive above the unit's own reading
    and the response targets offered to and used by the plan.
    """
    steps, endpoints = plan["steps"], plan["rooms_c"]
    if len(steps) not in (mpc_policy.HORIZON, 30) or len(endpoints) != len(steps):
        return {}
    generated = datetime.fromtimestamp(frame["ts"], UTC).isoformat()
    settings = [unit.copy() for unit in frame["units"]]
    traces = {
        unit["entity"]: {
            "generated_at": generated,
            "interval_minutes": int(mpc_policy.STEP_HOURS * 60),
            **({"durations_minutes": [15] * 8 + [60] * 22} if len(steps) == 30 else {}),
            "room_c": [],
            "setpoint_c": [],
            "fan_percent": [],
            "mode": [],
        }
        for unit in settings
    }
    starts = [unit.get("room_c") for unit in settings]
    for move, temps in zip(steps, endpoints, strict=True):
        if move["index"] is not None:
            settings[move["index"]].update(move["change"])
        for unit, temp, start in zip(settings, temps, starts, strict=True):
            trace = traces[unit["entity"]]
            if responses is not None:
                trace.setdefault("drive_k", []).append(
                    round(
                        device_response.drive(
                            responses,
                            unit["entity"],
                            unit["setpoint_c"],
                            start,
                            unit["fan"],
                        ),
                        2,
                    )
                    if unit["mode"] == "heat"
                    else None
                )
            trace["room_c"].append(temp)
            trace["setpoint_c"].append(unit["setpoint_c"])
            trace["fan_percent"].append(
                None if unit.get("quiet") else unit["fan"] or None
            )
            if "quiet" in unit:
                trace.setdefault("quiet", []).append(unit["quiet"])
            trace["mode"].append(unit["mode"])
        starts = temps
    for unit in frame["units"]:
        if targets := unit.get("response_targets"):
            trace = traces[unit["entity"]]
            trace["response_targets"] = dict(targets)
            trace["response_targets_used"] = sorted(
                name for name, value in targets.items() if value in trace["setpoint_c"]
            )
    return traces


class PredictiveControl:
    """Shared model and forecast, scoped to one native config entry."""

    def __init__(self, native, host):
        self.native = native
        self.host = host
        self.config = native.entry.data
        self.store = host.storage("mpc")
        self.model, self.history = {}, {}
        self.device_response = {}
        # When a head starts, keeps running and stops.
        self.runs = RunControl()
        # When each room is usually in use, from optional presence sensors.
        self.activity, self.activity_read = {}, None
        # Learned fan effects and running MPC fan trials, per head.
        self.fan_response = {}
        self.fan_action = None
        self.fan_dirty = False
        # Optional per-head fan feedback: learned signatures and the current
        # judgement. Both stay empty without a configured feedback sensor.
        self.fan_feedback = {}
        self.feedback = {}
        # When each head last reported a new mode or fan setting.
        self.setting_ts = {}
        self.profile_seeded_quarters = 0
        self._profile_lock = asyncio.Lock()
        self.responses = {}
        self.response_metrics = response_score.summary({})
        self.imported = 0
        self.forecast = {}
        self.return_bands = {}
        self.air = {}
        self.rollout = None
        self.diagnostics = {"status": "starting"}
        self.loaded = False
        self.model_reset = False
        self.deviations = {}
        self.preheats = {}
        self.preferences = {}
        self.checkpoint = 0
        self.inputs = None
        self.reference_frame = None

    async def _reset_invalid(self, payload):
        backup = self.host.storage("mpc.invalid")
        await backup.async_save(deepcopy(payload))
        _LOGGER.warning("Saved invalid MPC state to %s and reset the model", backup.key)
        self.model = {}
        # Residuals are relative to the base model, so they restart with it.
        self.device_response = {}
        self.imported = 0
        self.responses = {}
        self.response_metrics = response_score.summary({})
        self.model_reset = True
        self.diagnostics["model_reset"] = "model_reset_invalid_state"
        self.checkpoint = 0

    async def load(self):
        try:
            saved = await self.store.async_load()
            initial = saved is None
            if initial:
                saved = await self.host.run(
                    _read_seed, self.host.seed_path(".mpc.json")
                )
            if saved is not None:
                if not isinstance(saved, dict) or "sources" not in saved:
                    await self._reset_invalid(saved)
                elif saved["sources"] != sources(self.config):
                    _LOGGER.warning(
                        "ClimatIQ MPC sensor mapping changed, starting a new model"
                    )
                else:
                    mpc_learning.migrate(saved.get("model"), self.native.devices)
                    if not mpc_learning.valid_state(
                        saved.get("model"), self.native.devices
                    ):
                        await self._reset_invalid(saved)
                        saved = {**saved, "model": {}, "imported": 0, "responses": {}}
                    self.model = saved["model"]
                    self.device_response = (
                        self._restore_response(saved.get("device_response"))
                        if self.model
                        else {}
                    )
                    self.fan_response = self._restore_response(
                        saved.get("fan_response"), fan_response.restore
                    )
                    self.runs.state = self._restore_response(
                        saved.get("run_response"), run_response.restore
                    )
                    self.fan_feedback = self._restore_response(
                        saved.get("fan_feedback"), fan_feedback.restore
                    )
                    self.activity = self._restore_response(
                        saved.get("activity"), activity.restore
                    )
                    self.imported = (
                        self.model.get("samples", 0)
                        if initial
                        else saved.get("imported", 0)
                    )
                    self.history = (
                        saved.get("forecast")
                        if isinstance(saved.get("forecast"), dict)
                        else {}
                    )
                    mpc_learning.reset_pending(self.model)
                    self.history.pop("sample", None)
                    if not initial:
                        self._score(
                            saved.get("responses", {}),
                            None,
                            self.host.now().timestamp(),
                        )
            self.loaded = True
            if initial and self.imported:
                await self.save()
        except Exception:
            _LOGGER.exception("MPC restore failed, retaining native heating control")

    @staticmethod
    def _restore_response(learned, restore=device_response.restore):
        """Learned per-head state. Drop invalid devices, never fail setup."""
        try:
            restored = restore(learned)
        except Exception:
            _LOGGER.debug("Discarding device response state", exc_info=True)
            return {}
        if learned and restored != learned:
            _LOGGER.debug("Discarded invalid device response records")
        return restored

    def _response_summary(self, units):
        """Diagnostics must not cost a command."""
        try:
            return {
                u["entity"]: device_response.summary(self.device_response, u["entity"])
                for u in units
            }
        except Exception:
            _LOGGER.debug("Skipping device response diagnostics", exc_info=True)
            return {}

    def _run_summary(self, now):
        try:
            return self.runs.summary(now)
        except Exception:
            _LOGGER.debug("Skipping run response diagnostics", exc_info=True)
            return {}

    def _predictor(self, frame):
        """The joint model with every learned correction the planner uses."""
        try:
            return fan_response.wrap(
                self.fan_response,
                device_response.wrap(self.device_response, mpc_learning.predict),
                {
                    u["entity"]: sorted(self._labels(u["entity"]))
                    for u in frame["units"]
                },
            )
        except Exception:
            _LOGGER.debug("Ignoring device response", exc_info=True)
            return mpc_learning.predict

    async def save(self):
        if not self.loaded or not (self.model or self.history):
            return
        try:
            await self.store.async_save(
                deepcopy(
                    {
                        "model": self.model,
                        "responses": self.responses,
                        "imported": self.imported,
                        "forecast": self.history,
                        "device_response": self.device_response,
                        "fan_response": self.fan_response,
                        **(
                            {"run_response": self.runs.state} if self.runs.state else {}
                        ),
                        **({"activity": self.activity} if self.activity else {}),
                        **(
                            {"fan_feedback": self.fan_feedback}
                            if self.fan_feedback
                            else {}
                        ),
                        "sources": sources(self.config),
                    }
                )
            )
            self.checkpoint = self.host.now().timestamp()
        except Exception:
            _LOGGER.exception("Could not save ClimatIQ MPC history")

    def prepare(self, now, power, outdoor, plan, defrost, power_fresh=False):
        """power is the coordinator's learned meter judgement (control value);
        power_fresh says the value is a valid current observation for labels:
        a fresh report or a plausibly held on-change value."""
        self.forecast = {}
        self.rollout = None
        self.diagnostics = {"status": "inactive"}
        self.reference_frame = None
        meter = (
            self.host.state(self.config["power_sensor"])
            if self.config.get("power_sensor")
            else None
        )
        external = (
            self.host.state(self.config["outdoor_temperature"])
            if self.config.get("outdoor_temperature")
            else None
        )
        self.meter = {
            "ts": now.timestamp(),
            "power_w": power if _verified(meter) else None,
            "power_fresh": bool(_verified(meter) and power is not None and power_fresh),
        }
        self.inputs = (now, outdoor if _verified(external) else None, plan, defrost)

    def room_plans(self):
        if self.rollout is None or self.diagnostics["status"] != "active":
            return {}
        try:
            return _room_plans(*self.rollout, self.device_response)
        except (IndexError, KeyError, TypeError, ValueError):
            _LOGGER.exception("Could not display the MPC room plan")
            return {}

    async def seed_profile(self, coordinator):
        """Read the meter history once during setup."""
        try:
            buckets = await self.host.power_quarters(
                self.config["power_sensor"], self.host.now().timestamp()
            )
            async with self._profile_lock:
                self.profile_seeded_quarters = mpc_forecast.merge_quarters(
                    self.history, buckets
                )
                if self.profile_seeded_quarters and self.inputs:
                    plan = self.rollout[1] if self.rollout else {}
                    await self._publish(plan, [])
                    coordinator.mpc_forecast = self.forecast
                    coordinator.async_update_listeners()
        except Exception:
            _LOGGER.debug("Recorder profile unavailable", exc_info=True)

    async def seed_runs(self):
        """Learn starts and stops from recorded history instead of waiting days."""
        meter, outdoor = (
            self.config.get(k) for k in ("power_sensor", "outdoor_temperature")
        )
        defrost = self.config.get("defrost_active")
        units = [u for u in self.native.units if u.get("temperature")]
        if not (self.loaded and self.host.celsius and meter and outdoor):
            return
        # Heads that never heated alone have no record and no reason to look again.
        known = [
            self.runs.state[u["climate"]]
            for u in units
            if u["climate"] in self.runs.state
        ]
        if len(units) != len(self.native.units) or (
            known and all(record.get("seeded") for record in known)
        ):
            return
        try:
            now = self.host.now().timestamp()
            start = now - run_history.SPAN_S - 3600
            states = await self.host.recorded(
                {outdoor}
                | ({defrost} if defrost else set())
                | {u["climate"] for u in units}
                | {u["temperature"] for u in units},
                start,
                now,
            )
            power = await self.host.power_means(meter, start, now)
            past = await self.host.run(
                run_history.Recorded, units, outdoor, states, power, defrost
            )
            found = await self.host.run(past.quarters, now)
            # The Recorder read tells no quiet setting, which the joint model
            # uses. Without it, only live forecasts are a fair comparison.
            fair = not any(u.get("quiet_control") for u in units)
            added = 0
            for unit in units:
                entity = unit["climate"]
                if readings := found.get(entity):
                    added += await self.runs.seed(
                        self.host.run,
                        entity,
                        unit["temperature"],
                        readings,
                        past.frame,
                        self.model if fair else {},
                        self._predictor(past.frame(readings[-1]["ts"])),
                    )
                elif entity in self.runs.state:
                    self.runs.state[entity]["seeded"] = True
            if added:
                _LOGGER.info("Learned starts and stops from %d past quarters", added)
                await self.save()
        except Exception:
            _LOGGER.debug("Recorded starts and stops unavailable", exc_info=True)

    async def learn_activity(self):
        """Read when rooms were in use. Without news, the last profile stays."""
        now = self.host.now().timestamp()
        self.activity_read = now
        wanted = {
            u["climate"]: u["activity"] for u in self.native.units if u.get("activity")
        }
        if not wanted:
            return
        try:
            past = await self.host.recorded(
                {s for sources in wanted.values() for s in sources},
                activity.start_of(now, self.host.zone),
                now,
            )
            for entity, sources in wanted.items():
                shares = await self.host.run(
                    activity.learn,
                    [past.get(s, []) for s in sources],
                    now,
                    self.host.zone,
                )
                if shares:
                    self.activity[entity] = {
                        "sources": list(sources),
                        "shares": shares,
                    }
        except Exception:
            _LOGGER.debug("Presence history unavailable", exc_info=True)

    def _activity_due(self):
        """Once a day. The first read belongs to setup."""
        return (
            self.activity_read is not None
            and self.host.now().timestamp() - self.activity_read >= 86400
            and any(u.get("activity") for u in self.native.units)
        )

    def _usage(self, index):
        """Learned hourly use, if it stems from the sensors configured now."""
        record = self.activity.get(self.native.devices[index])
        sources = self.native.units[index].get("activity")
        if record and sources and set(record["sources"]) == set(sources):
            return record["shares"]
        return None

    def _targets(self, index, profile, target):
        """The comfort target now and at each change over the next day."""
        low, high = profile["min_c"], profile["max_c"]
        if not (shares := self._usage(index)):
            return {"target_c": target}
        path = [
            (ts, min(high, max(low, target + shift)))
            for ts, shift in activity.coming(
                shares, self.meter["ts"], self.host.zone, low, high
            )
        ]
        return {"target_c": path[0][1], "target_path": path}

    def _usage_summary(self, units):
        out = {}
        local = self.host.local(self.host.now())
        for i, p in enumerate(units):
            if self.native.units[i].get("activity"):
                out[self.native.devices[i]] = {"status": "collecting"}
                if shares := self._usage(i):
                    out[self.native.devices[i]] = {
                        "status": "active",
                        "shift_k": round(
                            activity.shift(shares, local, p["min_c"], p["max_c"]), 2
                        ),
                        "used_share": shares[local.hour],
                    }
        return out

    async def publish(self, plan=None, window=None):
        if self._activity_due():
            self.activity_read = self.host.now().timestamp()
            self.host.task(self.learn_activity(), "ClimatIQ room use")
        async with self._profile_lock:
            await self._publish(plan, window)

    async def _publish(self, plan, window):
        """Keep metering independent from command eligibility and model health."""
        try:
            history = deepcopy(self.history)
            self.forecast = await self.host.run(
                mpc_forecast.forecast,
                history,
                self.meter,
                plan or {},
                window or [],
                self.host.zone,
            )
            self.history = history
            if self.forecast:
                self.forecast["profile_seeded_quarters"] = self.profile_seeded_quarters
        except Exception:
            self.forecast = {}
            self.history.pop("sample", None)
            _LOGGER.exception("Skipping invalid MPC meter sample")
        if self.meter["ts"] - self.checkpoint >= 300:
            await self.save()

    def _preference(self, sensor, profile, local):
        if sensor is None:
            return {}
        # Feedback publication replaces the list, including on removal. Keeping
        # its reference makes the common unchanged comparison constant time.
        key = (
            sensor.comfort_records,
            len(sensor.comfort_records),
            sensor.comfort_storage_valid,
            sensor.unit["min_c"],
            sensor.unit["max_c"],
            profile["min_c"],
            profile["max_c"],
            local.date(),
            local.hour // BUCKET_HOURS,
        )
        cached = self.preferences.get(sensor.climate)
        if cached is None or cached[0] != key:
            cached = key, sensor.comfort_preference()
            self.preferences[sensor.climate] = cached
        return cached[1]

    def _frame(self, units):
        _, outdoor, _, defrost = self.inputs
        if defrost:
            self.diagnostics["input_issue"] = "defrost"
            return None
        if outdoor is None or not -60 <= outdoor <= 60:
            self.diagnostics.update(
                input_issue="outdoor",
                input_entity=self.config.get("outdoor_temperature"),
            )
            return None
        frame = {**self.meter, "outdoor_c": outdoor, "units": []}
        local = self.host.local(self.host.now())
        sensors = self.host.comfort_sensors()
        for i, p in enumerate(units):
            entity = self.native.devices[i]
            preference = self._preference(sensors.get(entity), p, local)
            device = self.host.state(entity)
            sensor = self.host.state(self.native.units[i]["temperature"])
            samples = p["samples"]
            if (
                not _verified(sensor)
                or not samples
                or not 5 <= samples[-1][1] <= 35
                or not 0 <= samples[-1][0] <= 1800
            ):
                self.diagnostics.update(
                    input_issue="room", input_entity=self.native.units[i]["temperature"]
                )
                return None
            if (
                not _verified(device)
                or p["mode"] not in ("heat", "off")
                or p["setpoint_c"] is None
                or not 16 <= p["setpoint_c"] <= 30
            ):
                self.diagnostics.update(input_issue="climate", input_entity=entity)
                return None
            frame["units"].append(
                {
                    "entity": entity,
                    "temperature": self.native.units[i]["temperature"],
                    "mode": p["mode"],
                    "room_c": samples[-1][1],
                    "min_c": p["min_c"],
                    "max_c": p["max_c"],
                    **self._targets(i, p, mpc_policy.comfort_target(p, preference)),
                    "setpoint_c": p["setpoint_c"],
                    "fan": _level(
                        quiet.fan_label(device, self.native.units[i], self.config)
                    ),
                    **(
                        {"quiet": quiet.read(self.host.state, self.native.units[i])}
                        if self.native.units[i].get("quiet_control")
                        else {}
                    ),
                    "trend": _trend(samples),
                    "reported_ts": sensor.last_reported.timestamp(),
                    # The unit's own probe, observed only for device_response.
                    "head_c": p.get("head_c"),
                    "head_ts": device.last_reported.timestamp(),
                    "fresh": cadence.fresh(p),
                    "air_k_h": self.air.get(entity, {}).get("adjustment_k_h", 0),
                    "air_source": self.air.get(entity, {}).get("source_id", ""),
                    "options": [],
                    "step_c": p.get("step_c")
                    if not p.get("blocked") and p["mode"] == "heat"
                    else None,
                    "device_min_c": p.get("device_min_c", 16),
                    "device_max_c": p.get("device_max_c", 30),
                }
            )
            if band := self.return_bands.get(entity):
                home = {"min_c": band["home_min_c"], "max_c": band["home_max_c"]}
                frame["units"][-1]["return_band"] = {
                    **band,
                    "home_target_c": mpc_policy.comfort_target(home, preference),
                }
        return frame

    def _score(self, state, result, now):
        # Diagnostics must not veto an otherwise valid controller decision.
        try:
            expired = response_score.expire(state, now)
            if result:
                response_score.record(state, result, now)
            if expired or result or state is not self.responses:
                metrics = response_score.summary(state)
                self.responses = state
                self.response_metrics = metrics
        except Exception:
            self.responses = {}
            self.response_metrics = {}
            _LOGGER.exception("Discarding invalid response diagnostics")

    def _observe(self, frame):
        # Stop-time saves can read the last committed snapshot throughout.
        model = deepcopy(self.model)
        if not mpc_learning.valid_state(model, self.native.devices):
            raise mpc_learning.InvalidModel("Invalid MPC model")
        result = mpc_learning.observe(model, frame)
        learned = self.device_response
        if result:
            # Audit-only learning must never veto the base model or control.
            try:
                learned = deepcopy(learned)
                device_response.observe(learned, result)
            except Exception:
                learned = {}
                _LOGGER.debug("Discarding device response state", exc_info=True)
        return model, result, learned

    def _track_deviations(self, units, now):
        """Only observed recovery clears the original prediction deadline."""
        for entity, unit in zip(self.native.devices, units, strict=True):
            if not unit["samples"]:
                continue
            age, temp = unit["samples"][-1]
            if unit["min_c"] <= temp <= unit["max_c"]:
                self.deviations.pop(entity, None)
                continue
            stamp = now - age
            record = self.deviations.setdefault(entity, {"cold_s": 0})
            if "below_since" in record:
                record["cold_s"] += max(0, stamp - record.pop("below_since"))
            if temp < unit["min_c"]:
                record["below_since"] = stamp

    def _confirmed_preheat(self, room, now):
        """Carry a cheap step into replans only after an echo and a measured rise."""
        entity = room["entity"]
        step = self.preheats.get(entity)
        if not step:
            return
        age = now - step["ts"]
        if age >= 7200 or room["room_c"] < room["min_c"] or room["mode"] != "heat":
            del self.preheats[entity]
            return
        if (
            age <= 900
            and room["setpoint_c"] == step["setpoint"]
            and room["room_c"] > max(step["start"], room["target_c"])
        ):
            step["confirmed"] = True
        if step.get("confirmed"):
            room["preheat_price"] = step["price"]

    def _labels(self, entity):
        """Percent labels within the configured fan range, by level."""
        config = self.native.fan.config
        low = config.get("fan_min_percent", 20)
        high = config.get("fan_max_percent", 40)
        return {
            _level(label): label
            for label in _modes(self.host.state(entity)) or ()
            if _level(label) and low <= _level(label) <= high
        }

    def _context(self, entity, device, profile, level):
        """Whether the unit delivers output: its own hvac_action, else the
        validated learned response threshold, else unknown."""
        activity = _activity(device) if device is not None else None
        if activity is not None:
            return "active" if activity else "idle"
        theta = device_response.threshold(self.device_response, entity)
        samples, setpoint = profile.get("samples"), profile.get("setpoint_c")
        if theta is None or not samples or setpoint is None:
            return None
        drive = device_response.drive(
            self.device_response, entity, setpoint, samples[-1][1], level
        )
        return "active" if drive > theta else "idle"

    def _feedback_step(self, units, now):
        """Learn and judge each configured fan feedback. Never costs control."""
        self.feedback = {}
        ts = now.timestamp()
        for i, entity in enumerate(self.native.devices):
            source = self.native.units[i].get("fan_feedback")
            if not source:
                continue
            try:
                sensor = self.host.state(source)
                device = self.host.state(entity)
                profile = units[i]
                level = (
                    _level(quiet.fan_label(device, self.native.units[i], self.config))
                    if _verified(device)
                    else 0
                )
                fan_feedback.observe(
                    self.fan_feedback,
                    entity,
                    source=source,
                    # Restored or assumed states are no reading.
                    value=sensor.state if _verified(sensor) else None,
                    reported_ts=sensor.last_reported.timestamp() if sensor else None,
                    now_ts=ts,
                    mode=profile["mode"],
                    level=level,
                    command_ts=self.setting_ts.get(entity),
                    context=self._context(entity, device, profile, level),
                )
                self.feedback[entity] = fan_feedback.assess(
                    self.fan_feedback, entity, now_ts=ts
                )
            except Exception:
                self.feedback.pop(entity, None)
                _LOGGER.debug("Skipping fan feedback", exc_info=True)

    def note_settings(self, entity, old, new, state):
        """Record the unit's own report time of a new mode or fan setting."""
        if old and new and state is not None and (old[0], old[2]) != (new[0], new[2]):
            self.setting_ts[entity] = state.last_updated.timestamp()

    def _delivered(self, entity):
        """Delivery evidence from usable, non-echo, settled feedback while the
        unit reports active heating, else None. A thermo-off is no evidence."""
        judged = self.feedback.get(entity, {})
        return judged.get("delivered") if judged.get("context") == "active" else None

    def fan_trial_due(self, i, u, now):
        """Whether a fan trial for this unit should start now, and why not."""
        native, entity = self.native, u["entity"]
        fan = native.fan
        if fan.config.get("fan_control") is not True:
            return {"due": False, "reason": "fan_control_off"}
        # Trials need the user's consent to fan learning trials.
        if fan.config.get("fan_exploration") is not True:
            return {"due": False, "reason": "trials_off"}
        if (
            fan.inhibited
            or entity not in native.allowed
            or native._paused(entity)
            or not native._fresh(i)
        ):
            return {"due": False, "reason": "unavailable"}
        owned = native.data.get("fan_owned")
        if owned and owned.get("action") == "mpc":
            # One owned fan per system: never trade a planned level for a trial.
            return {"due": False, "reason": "planned_level"}
        current = native.data["observed"][entity][2]
        upper = fan._next(entity, current)
        return fan_response.due(
            self.fan_response,
            entity,
            {**u, "fan": _level(current)},
            upper=_level(upper) if upper else None,
            outdoor=self.inputs[1],
            now_ts=now.timestamp(),
            window=fan_window(fan.config, self.host.local(now), fan_response.TRIAL_S),
            quiet=fan._quiet(entity, now, trial=True),
        )

    def _counterfactual(self, frame, i, level, quarters=fan_response.PROBE_S // 900):
        """Room after some quarters had the trial unit kept its old fan level."""
        predict = device_response.wrap(self.device_response, mpc_learning.predict)
        units = [dict(u) for u in frame["units"]]
        units[i]["fan"] = level
        current = {**frame, "units": units}
        for _ in range(quarters):
            result = predict(self.model, current, current["units"])
            if not result:
                return None
            units = [
                {**u, "room_c": t, "trend": t - u["room_c"]}
                for u, t in zip(current["units"], result["rooms_c"], strict=True)
            ]
            current = {**current, "units": units, "ts": current["ts"] + 900}
        return current["units"][i]["room_c"]

    def _fan_trial(self, frame, now, priority, command):
        """Advance or start one fan trial. Lock its unit in the frame.

        Returns (index, level, label, action) when the trial needs a fan write.
        """
        native = self.native
        fan = native.fan
        if fan.config.get("fan_control") is not True:
            return None
        state, ts = self.fan_response, frame["ts"]
        units = frame["units"]

        def others(i):
            return [
                [u["entity"], u["mode"], u["setpoint_c"], u["fan"]]
                for j, u in enumerate(units)
                if j != i
            ]

        busy = priority or command or native.data["pending"]
        for i, u in enumerate(units):
            entity = u["entity"]
            if not fan_response.locked(state, entity):
                continue
            before = fan_response.phase(state, entity)
            if command and command["index"] == i:
                # A conventional correction takes this unit back.
                action = fan_response.abort(state, entity, "correction", ts)
            else:
                action = fan_response.step(
                    state,
                    entity,
                    u,
                    now_ts=ts,
                    power=frame["power_w"] if frame["power_fresh"] else None,
                    others=others(i),
                    quiet=fan._quiet(entity, now, trial=True),
                    window=fan_window(fan.config, self.host.local(now)),
                    manual=native._paused(entity) or entity not in native.allowed,
                    delivered=self._delivered(entity),
                )
            last = state[entity].get("last") or {}
            if (
                action == "return"
                and last.get("outcome") == "completed"
                and last.get("at") == ts
                and last.get("head_offset_k") is not None
            ):
                device_response.learn_offset(
                    self.device_response,
                    entity,
                    u.get("temperature"),
                    last["fan"],
                    last["head_offset_k"],
                )
            trial = state[entity]["trial"]
            if fan_response.needs_counterfactual(state, entity):
                fan_response.set_counterfactual(
                    state, entity, self._counterfactual(frame, i, trial["from"])
                )
            if fan_response.phase(state, entity) != before:
                self.fan_dirty = True
            if trial:
                u["locked"] = True
            if action == "return" and trial and u["fan"] == trial["from"]:
                action = None
            # Handing a raised fan back outranks a correction, which follows
            # in the next cycle. Only an outstanding write delays it.
            blocked = native.data["pending"] if action == "return" else busy
            if action and trial and not blocked:
                level = trial["to"] if action == "probe" else trial["from"]
                label = self._labels(entity).get(level)
                if label:
                    return (
                        i,
                        level,
                        label,
                        "mpc_trial" if action == "probe" else "return",
                    )
            return None
        if busy:
            return None
        for i, u in enumerate(units):
            due = self.fan_trial_due(i, u, now)
            if due["due"]:
                fan_response.start(
                    state,
                    u["entity"],
                    {**u, "fan": due["from"]},
                    to=due["to"],
                    outdoor=self.inputs[1],
                    now_ts=ts,
                    others=others(i),
                )
                # The model's own error over the baseline quarter, removed later.
                fan_response.set_baseline_prediction(
                    state, u["entity"], self._counterfactual(frame, i, due["from"], 1)
                )
                self.fan_dirty = True
                u["locked"] = True
                return None
        return None

    def _fan_ages(self, frame):
        """Quarters since the planner set each unit's current fan level."""
        owned = self.native.data.get("fan_owned") or {}
        for u in frame["units"]:
            age = None
            if owned.get("entity") == u["entity"] and owned.get("action") == "mpc":
                age = max(0, int((frame["ts"] - owned["at"]) // 900))
            u["fan_quarters"] = age

    def _fan_summary(self, frame, now):
        if self.native.fan.config.get("fan_control") is not True:
            return {}
        try:
            return {
                u["entity"]: {
                    **fan_response.summary(
                        self.fan_response, u["entity"], self.inputs[1]
                    ),
                    "next": self.fan_trial_due(i, u, now),
                }
                for i, u in enumerate(frame["units"])
            }
        except Exception:
            _LOGGER.debug("Skipping fan response diagnostics", exc_info=True)
            return {}

    async def decide(self, units, command, priority):
        """Return (index, change, fan label) or None for native fallback."""
        if not self.loaded or self.inputs is None:
            self.diagnostics = {"status": "fallback", "reason": "storage"}
            return None
        now, _, raw, _ = self.inputs
        self.fan_action = None
        self.diagnostics = {
            "status": "fallback",
            "reason": "inputs",
            "samples": self.model.get("samples", 0),
        }
        try:
            self._track_deviations(units, now.timestamp())
            self._feedback_step(units, now)
            frame = self._frame(units)
            if frame:
                for u in frame["units"]:
                    # Optional evidence for device_response, only with feedback.
                    judged = self.feedback.get(u["entity"])
                    if (
                        judged
                        and judged["status"] == "measured"
                        and u["mode"] == "heat"
                    ):
                        if judged["actual"] == "level":
                            u["fan_active"] = True
                        elif judged["actual"] in ("off", "idle"):
                            u["fan_active"] = False
            self.reference_frame = frame
            labels = {}
            window = await self.host.run(
                _price_window, raw, self.config, now, self.meter
            )
            if not frame:
                mpc_learning.reset_pending(self.model)
                plan = {}
            else:
                if window and not window[0].get("flat"):
                    for room in frame["units"]:
                        self._confirmed_preheat(room, frame["ts"])
                try:
                    trial = self._fan_trial(frame, now, priority, command)
                except Exception:
                    _LOGGER.debug("Skipping MPC fan trial", exc_info=True)
                    trial = None
                self._fan_ages(frame)
                if self.fan_dirty:
                    # Every trial phase survives a restart.
                    self.fan_dirty = False
                    await self.save()
                if not priority and frame["power_fresh"]:
                    for i, (p, u) in enumerate(zip(units, frame["units"], strict=True)):
                        labels[i] = _options(
                            self.native, i, p, u, now, command, self.device_response
                        )
                try:
                    (
                        self.model,
                        result,
                        self.device_response,
                    ) = await self.host.run(self._observe, frame)
                except mpc_learning.InvalidModel:
                    await self._reset_invalid(
                        {"model": self.model, "sources": sources(self.config)}
                    )
                    self.diagnostics["reason"] = "model_reset_invalid_state"
                    await self.publish()
                    return None
                self._score(self.responses, result, frame["ts"])
                try:
                    await self.runs.observe(
                        self.host.run, frame, self.model, self._predictor(frame)
                    )
                except Exception:
                    _LOGGER.debug("Skipping run response", exc_info=True)
                if trial:
                    i, level, label, action = trial
                    self.fan_action = action
                    self.diagnostics = {
                        "status": "active",
                        "reason": "fan_trial",
                        "entity": self.native.devices[i],
                        "change": {"fan": level},
                        "samples": self.model.get("samples", 0),
                        "fan_response": self._fan_summary(frame, now),
                    }
                    await self.publish()
                    return i, {"fan": level}, label
                plan = {}
                if not priority and frame["power_w"] is not None:
                    predictor = self._predictor(frame)
                    plan = await self.host.run(
                        partial(
                            mpc_policy.plan,
                            responses=self.responses,
                            predictor=predictor,
                        ),
                        self.model,
                        frame,
                        window,
                        self.config.get("export_eur_kwh"),
                    )
                    if not command:
                        try:
                            plan = await self.runs.improve(
                                self.host.run,
                                frame,
                                plan,
                                window,
                                self.config.get("export_eur_kwh"),
                            )
                        except Exception:
                            _LOGGER.debug("Keeping the joint plan", exc_info=True)
                if priority:
                    self.diagnostics["reason"] = "native_priority"
                elif frame["power_w"] is None:
                    self.diagnostics.update(
                        input_issue="power",
                        input_entity=self.config.get("power_sensor"),
                    )
            overrode = None
            if plan:
                i, change = plan["index"], plan["change"]
                if not (
                    (i is None and change == {})
                    or (
                        type(i) is int
                        and 0 <= i < len(units)
                        and change in frame["units"][i]["options"]
                        and all(
                            type(v) is bool
                            if k == "quiet"
                            else type(v) in (float, int) and isfinite(v)
                            for k, v in change.items()
                        )
                    )
                ):
                    raise ValueError("MPC selected an inadmissible step")
                if command:
                    # Native has already checked sustained evidence with _safe_step.
                    j = command["index"]
                    room = frame["units"][j]
                    low, high = room["min_c"], room["max_c"]
                    record = self.deviations.get(room["entity"], {})
                    missed = record.get("deadline", float("inf")) <= frame["ts"]
                    prolonged = record.get("cold_s", 0) > 1800
                    if {"setpoint_c": command["to_c"]} not in room["options"]:
                        self.diagnostics["reason"] = "comfort_correction"
                        plan = {}
                    elif not low <= room["room_c"] <= high and (
                        missed or prolonged or not low <= plan["rooms_c"][1][j] <= high
                    ):
                        self.diagnostics["reason"] = "emergency_correction"
                        if missed or prolonged:
                            self.diagnostics["sub_reason"] = (
                                "prediction_missed" if missed else "prolonged_cold"
                            )
                        plan = {}
                    elif i != j or change.get("setpoint_c") != command["to_c"]:
                        record.setdefault("deadline", frame["ts"] + 1800)
                        overrode = {
                            "entity": room["entity"],
                            "setpoint_c": command["to_c"],
                        }
            await self.publish(plan, window)
            if not plan:
                return None
            responses = self._response_summary(frame["units"])
            self.diagnostics = {
                "status": "active",
                "samples": self.model.get("samples", 0),
                "power_fresh": frame["power_fresh"],
                "imported": self.imported,
                "target_samples": list(self.model.get("target_samples", [])),
                "price_slots": sum(not s.get("ranking_only") for s in window),
                "ventilation_correction_k": {
                    u["entity"]: mpc_learning.air_correction(self.model, u)
                    for u in frame["units"]
                },
                "device_response": responses,
                "run_response": self._run_summary(frame["ts"]),
                "room_use": self._usage_summary(units),
                "fan_response": self._fan_summary(frame, now),
                # Day control is still validated against the joint model alone.
                **(
                    {"day_horizon_basis": "base_model"}
                    if any(v.get("status") == "validated" for v in responses.values())
                    else {}
                ),
                "entity": self.native.devices[i] if i is not None else None,
                **_target_used(frame, i, change),
                **{
                    k: plan[k]
                    for k in (
                        "reason",
                        "basis",
                        "change",
                        "confidence",
                        "evaluations",
                        "horizon_hours",
                        "day_horizon",
                        "day_horizon_reason",
                        "day_horizon_samples",
                        "day_temperature_bias_k",
                        "day_worst_room",
                        "day_worst_room_bias_k",
                        "day_energy_bias_kwh",
                        "horizon_fallback",
                        "weather_fallback",
                        "energy_kwh",
                        "cost_eur",
                        "cost_horizon_h",
                    )
                    if k in plan
                },
            }
            if overrode:
                self.diagnostics["overrode_correction"] = overrode
            if "setpoint_c" in change and window and not window[0].get("flat"):
                room = frame["units"][i]
                if (
                    change["setpoint_c"] > room["setpoint_c"]
                    and room["room_c"] >= room["min_c"]
                ):
                    self.preheats[room["entity"]] = {
                        "ts": frame["ts"],
                        "start": room["room_c"],
                        "setpoint": change["setpoint_c"],
                        "price": mpc_policy.effective_price(
                            window[0],
                            self.config.get("export_eur_kwh"),
                            plan["power_w"][0],
                        ),
                    }
            selection = i, change, labels[i][change["fan"]] if "fan" in change else None
            self.rollout = frame, plan
            return selection
        except Exception:
            self.forecast = {}
            self.diagnostics["reason"] = "planner_error"
            _LOGGER.exception("MPC unavailable, falling back to native heat control")
            return None
        finally:
            if self.model_reset:
                self.diagnostics["model_reset"] = "model_reset_invalid_state"
