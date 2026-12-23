"""Pure room-temperature control for the ClimatIQ heating preview."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from math import ceil, floor, isfinite
from statistics import StatisticsError, linear_regression, median

LEGACY_HOLD_TARGET_C = 22.0
COLD_TREND_WINDOW_MIN = 15
SETTLED_STEP_MIN = 180.0
SETTLED_TREND_MIN = 60.0
SETTLED_MAX_SLOPE_K_PER_MIN = 0.1 / 60.0
SETTLED_MEAN_MIN = 60.0


@dataclass(frozen=True)
class RegulatorConfig:
    step_c: float = 0.5
    grid_c: float = 0.5
    min_step_interval_min: float = 5.0
    trend_window_min: float = 10.0
    lookahead_min: float = 10.0
    kp: float = 1.0
    ki_k_per_kh: float = 0.25
    comfort_margin_k: float = 0.2
    dead_time_min: float = 15.0
    cold_step_wait_min: float = 20.0
    deadband_k: float = 0.3
    deadband_cold_k: float = 0.1
    confirm_evals: int = 2
    strong_over_k: float = 1.5
    strong_trend_window_min: float = 15.0
    strong_persist_min: float = 10.0
    strong_warm_anchor: bool = False
    up_after_strong_min: float = 15.0
    strong_max_step_c: float = 2.0
    off_over_k: float = 1.5
    boost_below_k: float = 0.0
    boost_margin_k: float = 0.5
    boost_exit_k: float = 0.2
    boost_max_min: float = 30.0
    boost_cooldown_min: float = 30.0
    hold_bucket_k: float = 5.0
    hold_low_k: float = 3.0
    hold_high_k: float = 4.0
    stale_after_min: float = 30.0
    rise_learn_pause_min: float = 90.0
    reserve_margin_k: float = 0.3
    overshoot_budget_km: float = 30.0
    observation_window_s: float = 600.0


@dataclass(frozen=True)
class RoomTarget:
    target_c: float
    floor_c: float
    hvac: str
    fan_policy: str


@dataclass(frozen=True)
class RoomInput:
    now: datetime
    temps: tuple[tuple[datetime, float], ...]
    outdoor_c: float | None
    setpoint_c: float | None
    heating: bool
    fan_level: int | None
    clamp: tuple[float, float]
    fan_levels: int
    max_fan_level: int
    learning_allowed: bool
    damp_until: datetime | None
    control_temp_c: float | None = None
    sensor_id: str | None = None


@dataclass
class RoomState:
    hold_offset: dict[str, float] = field(default_factory=dict)
    last_outdoor_bucket_c: float | None = None
    last_floor_c: float | None = None
    floor_raised_at: datetime | None = None
    last_step_at: datetime | None = None
    boost_since: datetime | None = None
    boost_ended_at: datetime | None = None
    last_integrated_at: datetime | None = None
    last_cold_at: datetime | None = None
    cold_base_setpoint_c: float | None = None
    cold_base_floor_c: float | None = None
    cold_base_target_c: float | None = None
    cold_base_bucket_c: float | None = None
    cold_unwinding: bool = False
    cold_above_floor_at: datetime | None = None
    cold_flat_at: datetime | None = None
    pending_direction: str | None = None
    pending_count: int = 0
    strong_at: datetime | None = None
    last_floor_rise_at: datetime | None = None
    overshoot_km: float = 0.0
    last_overshoot_at: datetime | None = None
    settled_room_c: dict[str, dict[str, float]] = field(default_factory=dict)
    unwind_trial: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        """Return a JSON-serializable object for the executor state file."""
        return {
            "hold_offset": dict(self.hold_offset),
            "unwind_trial": dict(self.unwind_trial),
            "last_outdoor_bucket_c": self.last_outdoor_bucket_c,
            "last_floor_c": self.last_floor_c,
            "floor_raised_at": _isoformat(self.floor_raised_at),
            "last_step_at": _isoformat(self.last_step_at),
            "boost_since": _isoformat(self.boost_since),
            "boost_ended_at": _isoformat(self.boost_ended_at),
            "pending_direction": self.pending_direction,
            "pending_count": self.pending_count,
            "strong_at": _isoformat(self.strong_at),
            "last_integrated_at": _isoformat(self.last_integrated_at),
            "last_cold_at": _isoformat(self.last_cold_at),
            "cold_base_setpoint_c": self.cold_base_setpoint_c,
            "cold_base_floor_c": self.cold_base_floor_c,
            "cold_base_target_c": self.cold_base_target_c,
            "cold_base_bucket_c": self.cold_base_bucket_c,
            "cold_unwinding": self.cold_unwinding,
            "cold_above_floor_at": _isoformat(self.cold_above_floor_at),
            "cold_flat_at": _isoformat(self.cold_flat_at),
            "last_floor_rise_at": _isoformat(self.last_floor_rise_at),
            "overshoot_km": self.overshoot_km,
            "last_overshoot_at": _isoformat(self.last_overshoot_at),
            "settled_room_c": {
                bucket: dict(temperatures)
                for bucket, temperatures in self.settled_room_c.items()
            },
        }

    @classmethod
    def from_json(
        cls, data: dict, *, warn: Callable[[str], None] | None = None
    ) -> "RoomState":
        legacy = "hold_offset" not in data
        holds = data.get("hold" if legacy else "hold_offset", {})
        for bucket, value in holds.items():
            if (
                (bucket != "none" and not isfinite(float(bucket)))
                or type(value) not in (int, float)
                or not isfinite(value)
            ):
                raise ValueError("invalid room hold")
        return cls(
            hold_offset={
                bucket: value - LEGACY_HOLD_TARGET_C if legacy else value
                for bucket, value in holds.items()
            },
            last_outdoor_bucket_c=data.get("last_outdoor_bucket_c"),
            last_floor_c=data.get("last_floor_c"),
            floor_raised_at=_parse_time(data.get("floor_raised_at")),
            last_step_at=_parse_time(data.get("last_step_at")),
            boost_since=_parse_time(data.get("boost_since")),
            boost_ended_at=_parse_time(data.get("boost_ended_at")),
            pending_direction=data.get("pending_direction"),
            pending_count=data.get("pending_count", 0),
            strong_at=_parse_time(data.get("strong_at")),
            last_integrated_at=_parse_time(data.get("last_integrated_at")),
            last_cold_at=_parse_time(data.get("last_cold_at")),
            cold_base_setpoint_c=data.get("cold_base_setpoint_c"),
            cold_base_floor_c=data.get("cold_base_floor_c"),
            cold_base_target_c=data.get("cold_base_target_c"),
            cold_base_bucket_c=data.get("cold_base_bucket_c"),
            cold_unwinding=data.get("cold_unwinding", False),
            cold_above_floor_at=_parse_time(data.get("cold_above_floor_at")),
            cold_flat_at=_parse_time(data.get("cold_flat_at")),
            last_floor_rise_at=_parse_time(data.get("last_floor_rise_at")),
            overshoot_km=data.get("overshoot_km", 0.0),
            last_overshoot_at=_parse_time(data.get("last_overshoot_at")),
            settled_room_c=_parse_settled_room_c(data.get("settled_room_c", {}), warn),
            unwind_trial=_parse_unwind_trial(data.get("unwind_trial", {})),
        )


@dataclass(frozen=True)
class Decision:
    hvac: str
    setpoint_c: float | None
    fan_level: int
    reason: str
    predicted_c: float | None
    cold_reason: str | None = None
    overshoot_before_step_km: float | None = None
    evaluation: dict[str, float | None] = field(default_factory=dict)
    commit_cold_episode_on_step: bool = False


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _finite_number(value: str | float) -> bool:
    try:
        return isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _parse_settled_room_c(raw, warn) -> dict[str, dict[str, float]]:
    if not isinstance(raw, dict):
        if warn:
            warn("discarding invalid settled_room_c mapping")
        return {}
    settled = {}
    for bucket, temperatures in raw.items():
        if not _finite_number(bucket) or not isinstance(temperatures, dict):
            if warn:
                warn(f"discarding invalid settled_room_c bucket {bucket!r}")
            continue
        valid = {}
        for setpoint, temp in temperatures.items():
            if (
                _finite_number(setpoint)
                and type(temp) in (int, float)
                and _finite_number(temp)
            ):
                valid[setpoint] = temp
            elif warn:
                warn(f"discarding invalid settled_room_c entry {bucket!r}/{setpoint!r}")
        if valid:
            settled[bucket] = valid
    return settled


def _parse_unwind_trial(raw) -> dict:
    try:
        if not raw:
            return {}
        for key in ("at", "sample_at"):
            if _parse_time(raw[key]).tzinfo is None:
                return {}
        for key in ("setpoint_c", "target_c", "floor_c", "sample_c"):
            if type(raw[key]) not in (int, float) or not isfinite(raw[key]):
                return {}
        if raw["bucket"] == "none" or not _finite_number(raw["bucket"]):
            return {}
        if raw["fan_level"] is not None and type(raw["fan_level"]) is not int:
            return {}
        if raw["sensor_id"] is not None and not isinstance(raw["sensor_id"], str):
            return {}
        return dict(raw)
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}


def _age_minutes(now: datetime, timestamp: datetime) -> float:
    return (now.timestamp() - timestamp.timestamp()) / 60.0


def time_weighted_temperature(
    samples: tuple[tuple[datetime, float], ...],
    now: datetime,
    window_s: float,
) -> float | None:
    """Weight each reading by its duration, after Akkudoktor-EOS's observation window."""
    points = sorted(
        {at: temp for at, temp in samples if at <= now and isfinite(temp)}.items()
    )
    if not points:
        return None
    start = now - timedelta(seconds=window_s)
    if sum(at >= start for at, _ in points) < 3:
        return points[-1][1]
    covered_since = max(start, points[0][0])
    area = sum(
        temp * (end - max(at, start)).total_seconds()
        for (at, temp), end in zip(points, [at for at, _ in points[1:]] + [now])
        if end > start
    )
    return area / (now - covered_since).total_seconds()


def trend_k_per_min(
    temps: tuple[tuple[datetime, float], ...], now: datetime, window_min: float
) -> float | None:
    """Return the least-squares slope of readings in the trailing window."""
    samples = [
        (-age, temp)
        for timestamp, temp in temps
        if 0 <= (age := _age_minutes(now, timestamp)) <= window_min
    ]
    return _slope(samples)


def _slope(samples: list[tuple[float, float]]) -> float | None:
    if len(samples) < 2:
        return None
    times, temps = zip(*samples)
    try:
        return linear_regression(times, temps).slope
    except StatisticsError:
        return None


def _settled_trend_k_per_min(inp: RoomInput, last_step_at: datetime) -> float | None:
    samples = [
        (-age, temp)
        for timestamp, temp in inp.temps
        if timestamp >= last_step_at and (age := _age_minutes(inp.now, timestamp)) >= 0
    ]
    newest = max((minute for minute, _ in samples), default=0.0)
    anchor = max(
        (minute for minute, _ in samples if minute <= newest - SETTLED_TREND_MIN),
        default=None,
    )
    if anchor is None:
        return None
    return _slope([(minute, temp) for minute, temp in samples if minute >= anchor])


def _elapsed(now: datetime, timestamp: datetime | None, minutes: float) -> bool:
    return timestamp is None or _age_minutes(now, timestamp) >= minutes


def _end_cold_episode(state: RoomState) -> None:
    state.cold_base_setpoint_c = None
    state.cold_base_floor_c = None
    state.cold_base_target_c = None
    state.cold_base_bucket_c = None
    state.cold_unwinding = False
    state.cold_above_floor_at = None
    state.cold_flat_at = None


def _settled_setpoint(
    observations: dict[str, float], minimum_room_c: float
) -> float | None:
    return min(
        (
            float(setpoint)
            for setpoint, room_c in observations.items()
            if room_c >= minimum_room_c
        ),
        default=None,
    )


def _fan(
    cfg: RegulatorConfig,
    target: RoomTarget,
    inp: RoomInput,
    state: RoomState,
    temp: float | None,
    cold: bool,
) -> int:
    max_level = min(inp.fan_levels, inp.max_fan_level)
    fixed_level = next(
        (
            level
            for level in range(1, inp.fan_levels + 1)
            if target.fan_policy == f"fixed:{level}"
        ),
        None,
    )
    can_boost = fixed_level is None and temp is not None and max_level >= 2
    if state.boost_since is not None:
        if (
            can_boost
            and temp < target.target_c - cfg.boost_exit_k
            and not _elapsed(inp.now, state.boost_since, cfg.boost_max_min)
        ):
            return 2
        state.boost_since = None
        state.boost_ended_at = inp.now
    elif (
        can_boost
        and cold
        and temp < target.floor_c - cfg.boost_margin_k
        and temp < target.target_c - max(cfg.boost_below_k, cfg.boost_exit_k)
        and _elapsed(inp.now, state.boost_ended_at, cfg.boost_cooldown_min)
    ):
        state.boost_since = inp.now
        return 2
    return min(fixed_level or 1, max_level)


def _on_grid(value, grid):
    ticks = value / grid
    return isfinite(ticks) and abs(ticks - round(ticks)) <= 1e-7


def _clamp(value: float, lower: float, upper: float) -> float:
    return min(max(value, lower), upper)


def _confirm_direction(previous, state, direction, required):
    count = previous.pending_count if previous.pending_direction == direction else 0
    state.pending_direction = direction
    state.pending_count = min(count + 1, required)


def _hold_for_bucket(
    state: RoomState, bucket: str, target_c: float, fallback: float
) -> float:
    if bucket in state.hold_offset:
        return target_c + state.hold_offset[bucket]
    distance_from = float(bucket) if bucket != "none" else state.last_outdoor_bucket_c
    learned = [
        (float(key), offset)
        for key, offset in state.hold_offset.items()
        if key != "none"
    ]
    if learned:
        if distance_from is None:
            _, offset = min(
                learned, key=lambda pair: abs(target_c + pair[1] - fallback)
            )
        else:
            _, offset = min(
                learned, key=lambda pair: (abs(pair[0] - distance_from), pair[0])
            )
        return target_c + offset
    return (
        target_c + state.hold_offset["none"]
        if "none" in state.hold_offset
        else fallback
    )


def _sustained_warm(cfg: RegulatorConfig, target: RoomTarget, inp: RoomInput) -> bool:
    if not cfg.strong_persist_min:
        return True
    aged = [
        (age, temp)
        for ts, temp in inp.temps
        if 0 <= (age := _age_minutes(inp.now, ts)) <= cfg.strong_persist_min + 5
    ]
    anchor = min(
        (sample for sample in aged if sample[0] >= cfg.strong_persist_min),
        default=None,
    )
    threshold = target.target_c + cfg.strong_over_k
    # A dense burst of warm readings can dominate the median by itself.
    if anchor is None or (cfg.strong_warm_anchor and anchor[1] < threshold):
        return False
    recent = [temp for age, temp in aged if age < cfg.strong_persist_min]
    return bool(recent) and median([anchor[1], *recent]) >= threshold


def regulate(
    cfg: RegulatorConfig, target: RoomTarget, inp: RoomInput, state: RoomState
) -> tuple[Decision, RoomState]:
    """Propose a device command and return updated state without mutating inputs."""
    previous = state
    state = replace(
        state,
        hold_offset=dict(state.hold_offset),
        unwind_trial=dict(state.unwind_trial),
        last_integrated_at=None,
        last_overshoot_at=None,
        overshoot_km=min(state.overshoot_km, 2 * cfg.overshoot_budget_km),
        pending_direction=None,
        pending_count=0,
    )
    if any(
        type(value) not in (int, float) or not isfinite(value) for _, value in inp.temps
    ):
        state.unwind_trial = {}
        newest_at = max((at for at, _ in inp.temps if at <= inp.now), default=None)
        invalid_latest = any(
            at == newest_at and (type(value) not in (int, float) or not isfinite(value))
            for at, value in inp.temps
        )
        inp = replace(
            inp,
            temps=tuple(
                (at, value)
                for at, value in inp.temps
                if not invalid_latest
                and type(value) in (int, float)
                and isfinite(value)
            ),
        )
    if inp.control_temp_c is not None and not isfinite(inp.control_temp_c):
        state.unwind_trial = {}
        inp = replace(inp, control_temp_c=None)
    hold_low = target.target_c - cfg.hold_low_k
    hold_high = target.target_c + cfg.hold_high_k
    raw_low = max(inp.clamp[0], hold_low)
    raw_high = min(inp.clamp[1], hold_high)
    grid = cfg.grid_c
    low, high = ceil(raw_low / grid) * grid, floor(raw_high / grid) * grid
    current = inp.setpoint_c
    on_grid = current is not None and _on_grid(current, grid)
    held = current if on_grid and low <= current <= high else None
    hvac = target.hvac if inp.heating else "off"
    latest = max(
        (
            (-age, temp)
            for ts, temp in inp.temps
            if (age := _age_minutes(inp.now, ts)) >= 0
        ),
        key=lambda sample: sample[0],
        default=None,
    )
    raw_temp = latest[1] if latest is not None else None
    recent_median = forecast_slope = evaluation_prediction = hold = None

    def finish(decision: Decision) -> tuple[Decision, RoomState]:
        return replace(
            decision,
            evaluation={
                "raw_temp": raw_temp,
                "median": recent_median,
                "slope_k_per_h": forecast_slope * 60
                if forecast_slope is not None
                else None,
                "predicted": evaluation_prediction,
                "hold": hold,
            },
        ), state

    if state.floor_raised_at is not None and (
        (state.last_step_at is not None and state.last_step_at >= state.floor_raised_at)
        or _elapsed(
            inp.now,
            state.floor_raised_at,
            max(cfg.dead_time_min, cfg.min_step_interval_min),
        )
    ):
        state.floor_raised_at = None
    if state.last_floor_c is not None:
        if target.floor_c > state.last_floor_c:
            state.floor_raised_at = inp.now
            state.last_floor_rise_at = inp.now
        elif target.floor_c < state.last_floor_c:
            state.floor_raised_at = None
        state.last_floor_c = target.floor_c
    if latest is None or latest[0] < -cfg.stale_after_min:
        state.unwind_trial = {}
        state.cold_above_floor_at = None
        state.cold_flat_at = None
        fan = _fan(cfg, target, inp, state, temp=None, cold=False)
        return finish(Decision(hvac, held, fan, "stale_sensor", None))

    raw_temp = latest[1]
    latest_at = max(ts for ts, _ in inp.temps if ts <= inp.now)
    temp = raw_temp if inp.control_temp_c is None else inp.control_temp_c
    state.last_floor_c = target.floor_c
    # Give a rising floor one prompt grid step while the delayed room still catches up.
    floor_rising = state.floor_raised_at is not None and raw_temp < target.floor_c + 0.2
    measured_slope = trend_k_per_min(inp.temps, inp.now, cfg.trend_window_min)
    damped = not _elapsed(inp.now, inp.damp_until, 0)
    slope = 0.0 if damped else measured_slope or 0.0
    lookahead = max(cfg.lookahead_min, 40.0) if slope < 0 else cfg.lookahead_min
    predicted = temp + slope * lookahead
    raw_predicted = raw_temp + slope * lookahead
    forecast_slope = slope
    # A short rise alone can overstate how fast the room is warming.
    if slope > 0 and cfg.trend_window_min < COLD_TREND_WINDOW_MIN:
        longer_slope = trend_k_per_min(inp.temps, inp.now, COLD_TREND_WINDOW_MIN)
        forecast_slope = min(slope, longer_slope or 0.0)
    dead_time_prediction = raw_temp + forecast_slope * cfg.dead_time_min
    evaluation_prediction = dead_time_prediction if slope > 0 else predicted
    recent = [value for ts, value in inp.temps if 0 <= _age_minutes(inp.now, ts) <= 10]
    recent_median = median(recent) if recent else raw_temp
    above = temp - target.target_c
    comfort_target = target.target_c + cfg.comfort_margin_k
    if temp <= comfort_target:
        state.overshoot_km = 0.0
    overshoot_dt = 0.0
    if inp.heating and target.hvac == "heat":
        state.last_overshoot_at = inp.now
        if previous.last_overshoot_at is not None:
            overshoot_dt = _clamp(
                _age_minutes(inp.now, previous.last_overshoot_at),
                0.0,
                cfg.stale_after_min,
            )
            state.overshoot_km = min(
                state.overshoot_km + max(0.0, temp - comfort_target) * overshoot_dt,
                2 * cfg.overshoot_budget_km,
            )
    reason = "hold"
    if target.hvac == "off":
        reason = "target_off"
    elif (
        inp.heating
        and min(temp, raw_temp) - target.target_c > cfg.off_over_k
        and current is not None
        and current <= low
    ):
        state.unwind_trial = {}
        fan = _fan(cfg, target, inp, state, temp=None, cold=False)
        # The device minimum can be below the normal regulation range.
        minimum = (
            current
            if on_grid and current >= inp.clamp[0]
            else ceil(inp.clamp[0] / grid) * grid
        )
        if minimum > inp.clamp[1]:
            minimum = None
        return finish(Decision(hvac, minimum, fan, "hold_far_above", predicted))
    elif not inp.heating and min(temp, raw_temp) < target.target_c:
        hvac, reason = target.hvac, "on_below_target"

    if hvac == "off" or low > high:
        state.unwind_trial = {}
        fan = _fan(cfg, target, inp, state, temp=None, cold=False)
        if hvac != "off":
            reason = "no_setpoint_in_range"
        elif not inp.heating or target.hvac == "off":
            _end_cold_episode(state)
        return finish(Decision(hvac, held, fan, reason, predicted))

    bucket = "none"
    bucket_c = None
    if inp.outdoor_c is not None:
        bucket_c = float(floor(inp.outdoor_c / cfg.hold_bucket_k) * cfg.hold_bucket_k)
        state.last_outdoor_bucket_c = bucket_c
        bucket = str(bucket_c)
    same_cold_goal = state.cold_base_floor_c in (
        None,
        target.floor_c,
    ) and state.cold_base_target_c in (None, target.target_c)
    fallback = state.cold_base_setpoint_c
    if fallback is not None and not same_cold_goal:
        fallback = target.target_c
    if fallback is None:
        fallback = current
    if fallback is None or not low <= fallback <= high:
        fallback = target.target_c
    hold = _clamp(
        _hold_for_bucket(state, bucket, target.target_c, fallback), hold_low, hold_high
    )
    hold_before_learning = hold
    recovery_learning_paused = not _elapsed(
        inp.now, state.last_floor_rise_at, cfg.rise_learn_pause_min
    )
    observations = state.settled_room_c.get(bucket, {})
    trial = state.unwind_trial
    if trial:
        # A proposed reduction is evidence only after actuator feedback confirms it.
        # A broken measurement history cannot disprove a previously learned hold.
        at = _parse_time(trial["at"])
        sample = (_parse_time(trial["sample_at"]), trial["sample_c"])
        if (
            current != trial["setpoint_c"]
            or state.last_step_at is None
            or not at
            <= state.last_step_at
            <= at + timedelta(minutes=cfg.min_step_interval_min)
            or target.target_c != trial["target_c"]
            or target.floor_c != trial["floor_c"]
            or bucket != trial["bucket"]
            or inp.fan_level != trial["fan_level"]
            or inp.sensor_id != trial["sensor_id"]
            or not inp.heating
            or not inp.learning_allowed
            or damped
            or sample not in inp.temps
            or _age_minutes(inp.now, sample[0]) > cfg.stale_after_min
            or abs(raw_temp - sample[1]) > cfg.strong_over_k
            or _elapsed(inp.now, at, SETTLED_STEP_MIN)
        ):
            state.unwind_trial = {}
        else:
            state.unwind_trial = {
                **trial,
                "sample_at": _isoformat(latest_at),
                "sample_c": raw_temp,
            }
            if (
                _elapsed(
                    inp.now,
                    state.last_step_at,
                    max(cfg.dead_time_min, cfg.cold_step_wait_min),
                )
                and recent_median < target.floor_c - 0.1
                and raw_temp < target.floor_c - 0.1
                and measured_slope is not None
                and measured_slope <= 0
            ):
                key = str(float(current))
                if key in observations:
                    observations = {
                        **observations,
                        key: min(observations[key], recent_median),
                    }
                    state.settled_room_c = {
                        **state.settled_room_c,
                        bucket: observations,
                    }
                state.unwind_trial = {}
    # Estimate each setpoint from settled observations in this outdoor bucket.
    if (
        inp.learning_allowed
        and inp.outdoor_c is not None
        and current is not None
        and on_grid
        and overshoot_dt > 0
        and not recovery_learning_paused
        and not damped
        and state.last_step_at is not None
        and _elapsed(inp.now, state.last_step_at, SETTLED_STEP_MIN)
        and (settled_trend := _settled_trend_k_per_min(inp, state.last_step_at))
        is not None
        and abs(settled_trend) <= SETTLED_MAX_SLOPE_K_PER_MIN + 1e-12
    ):
        key = str(float(current))
        mean = observations.get(key, recent_median)
        room_c = mean + (recent_median - mean) * min(overshoot_dt / SETTLED_MEAN_MIN, 1)
        observations = {**observations, key: room_c}
        state.settled_room_c = {**state.settled_room_c, bucket: observations}
    if (
        cfg.ki_k_per_kh > 0
        and inp.learning_allowed
        and inp.heating
        and current is not None
    ):
        state.last_integrated_at = inp.now
        if bucket not in state.hold_offset:
            state.hold_offset[bucket] = hold - target.target_c
        if previous.last_integrated_at is not None:
            dt = _age_minutes(inp.now, previous.last_integrated_at)
            error = comfort_target - temp
            saturated = (error > 0 and current >= high) or (
                error < 0 and current <= low
            )
            response_age = (
                dt
                if state.last_step_at is None
                else _age_minutes(inp.now, state.last_step_at) - cfg.dead_time_min
            )
            if (
                0 < dt <= cfg.stale_after_min
                and response_age >= 0
                and not saturated
                and (
                    error <= 0
                    or (
                        not recovery_learning_paused
                        and state.cold_base_setpoint_c is None
                    )
                )
            ):
                hold = _clamp(
                    hold + cfg.ki_k_per_kh * error * min(dt, response_age) / 60,
                    hold_low,
                    hold_high,
                )
                state.hold_offset[bucket] = hold - target.target_c

    cold = bool(recent) and recent_median < target.floor_c - 0.1
    deeply_cold = cold and recent_median <= target.floor_c - 0.5
    cold_cap = floor((hold + 2 * grid) / grid) * grid
    restoring_low_setpoint = (
        state.cold_base_setpoint_c is not None
        and state.cold_base_setpoint_c + grid < hold
    )
    if deeply_cold and current is not None:
        # A settled deficit justifies another recovery step once its response is due.
        cold_cap = max(cold_cap, current + grid)
    fan = _fan(cfg, target, inp, state, temp=raw_temp, cold=cold and slope <= 0)
    reserve_floor = target.floor_c + cfg.reserve_margin_k
    settled_floor_setpoint = _settled_setpoint(observations, target.floor_c)
    if state.cold_base_setpoint_c is not None:
        base = max(hold, state.cold_base_setpoint_c if same_cold_goal else low)
        base = _clamp(ceil((base - 1e-9) / grid) * grid, low, high)
        # A learned landing must hold the floor on this bucket and hardware grid.
        proven = min(
            (
                setpoint
                for key, room_c in observations.items()
                if room_c >= target.floor_c
                and base <= (setpoint := float(key)) <= high
                and current is not None
                and setpoint < current
                and _on_grid(setpoint, grid)
            ),
            default=None,
        )
        if (
            current is not None
            and current > base
            and (state.cold_base_setpoint_c > target.floor_c or proven is not None)
            and (
                state.cold_unwinding
                or current - state.cold_base_setpoint_c >= 2 * grid
                or proven is not None
            )
            and (
                proven is not None
                or (
                    (bucket_c is None or state.cold_base_bucket_c in (None, bucket_c))
                    and not (recovery_learning_paused or restoring_low_setpoint)
                )
            )
            # Confirm a bucket change before using that bucket's settled readings.
            and (bucket_c is None or previous.last_outdoor_bucket_c in (None, bucket_c))
            and raw_temp >= target.floor_c
            and forecast_slope > 0
            and dead_time_prediction >= comfort_target
        ):
            next_step = max(base, ceil((current - grid) / grid) * grid)
            landing = (
                proven
                if proven is not None
                else max(base, min(next_step, ceil(reserve_floor / grid) * grid))
            )
            setpoint = (
                base
                if bucket_c is not None
                and proven == base
                and dead_time_prediction >= comfort_target + cfg.deadband_k
                else max(landing, next_step)
            )
            # A warm raw spike or old landing evidence cannot replace recovery
            # of the observed room. Unwind one grid step, then await its response.
            room_recovering = temp < target.target_c
            if room_recovering:
                setpoint = max(setpoint, next_step)
            if not any(
                float(key) == setpoint and room_c < target.floor_c
                for key, room_c in observations.items()
            ):
                interval = max(
                    cfg.min_step_interval_min,
                    cfg.dead_time_min
                    if room_recovering and previous.cold_unwinding
                    else 0,
                )
                if not _elapsed(inp.now, state.last_step_at, interval):
                    return finish(
                        Decision(hvac, held, fan, "min_interval", dead_time_prediction)
                    )
                if setpoint == landing:
                    _end_cold_episode(state)
                else:
                    state.cold_unwinding = True
                    state.cold_above_floor_at = None
                    state.cold_flat_at = None
                state.last_step_at = inp.now
                state.unwind_trial = (
                    {
                        "at": _isoformat(inp.now),
                        "sample_at": _isoformat(latest_at),
                        "sample_c": raw_temp,
                        "setpoint_c": setpoint,
                        "target_c": target.target_c,
                        "floor_c": target.floor_c,
                        "bucket": bucket,
                        "fan_level": inp.fan_level,
                        "sensor_id": inp.sensor_id,
                    }
                    if inp.learning_allowed and bucket_c is not None
                    else {}
                )
                overshoot_before_step = state.overshoot_km
                state.overshoot_km = 0.0
                return finish(
                    Decision(
                        hvac,
                        setpoint,
                        fan,
                        "cold_unwind",
                        dead_time_prediction,
                        overshoot_before_step_km=overshoot_before_step,
                        commit_cold_episode_on_step=True,
                    )
                )
        sample_at = inp.now + timedelta(minutes=latest[0])
        if raw_temp < target.floor_c or previous.last_floor_c != target.floor_c:
            state.cold_above_floor_at = None
            state.cold_flat_at = None
        if raw_temp >= target.floor_c:
            state.cold_above_floor_at = state.cold_above_floor_at or sample_at
            if not damped and measured_slope is not None and measured_slope <= 0:
                state.cold_flat_at = state.cold_flat_at or sample_at
            else:
                state.cold_flat_at = None
        if (
            min(raw_temp, recent_median) >= comfort_target
            or (
                state.cold_above_floor_at is not None
                and _elapsed(
                    sample_at, state.cold_above_floor_at, 2 * cfg.cold_step_wait_min
                )
            )
            or (
                state.cold_flat_at is not None
                and _elapsed(sample_at, state.cold_flat_at, cfg.dead_time_min)
            )
        ):
            _end_cold_episode(state)
    if cold:
        # A cold room keeps voting up while short-term sensor noise changes the trend.
        _confirm_direction(previous, state, "up", cfg.confirm_evals)
    predicted_above = predicted - target.target_c
    strong = (
        above >= cfg.strong_over_k
        and predicted_above >= cfg.strong_over_k
        and not damped
        and (trend_k_per_min(inp.temps, inp.now, cfg.strong_trend_window_min) or 0) > 0
        and _sustained_warm(cfg, target, inp)
        and _elapsed(inp.now, state.strong_at, cfg.dead_time_min)
    )
    excess = predicted - comfort_target
    deadband = cfg.deadband_cold_k if excess < 0 else cfg.deadband_k
    desired = hold - cfg.kp * excess if abs(excess) > deadband + 1e-9 else hold
    desired = _clamp(desired, hold - grid, hold + grid)
    desired = _clamp(desired, low, high)
    lower_room_c = observations.get(str(float(current - grid))) if on_grid else None
    # A spent budget bypasses the normal reserve only with evidence for this step.
    budget_step = (
        state.overshoot_km >= cfg.overshoot_budget_km
        and excess > cfg.deadband_k
        and lower_room_c is not None
        and lower_room_c >= target.floor_c + cfg.reserve_margin_k
    )
    pi_low = _clamp(ceil((hold - grid) / grid) * grid, low, high)
    pi_high = _clamp(floor((hold + grid) / grid) * grid, low, high)
    # A marginal forecast uses the regular PI confirmation and dead time.
    floor_correction = (
        on_grid
        and bool(recent)
        and not cold
        and measured_slope is not None
        and recent_median <= target.floor_c
        and raw_predicted < target.floor_c + cfg.deadband_cold_k
        and (slope <= 0 or current < cold_cap)
    )
    if floor_correction:
        desired = current + grid
    elif budget_step:
        desired = current - grid
    floor_reserve = min(raw_temp, raw_predicted, recent_median) < target.floor_c + (
        cfg.reserve_margin_k if budget_step else grid
    )
    forecast_excess = dead_time_prediction - comfort_target
    # Apply forecast confirmation only when it enables a step the PI would not take.
    forecast_step = (
        on_grid
        and (cold or floor_rising or floor_reserve or current - desired < 0.75 * grid)
        and forecast_slope > 0
        and raw_temp >= target.floor_c
        and raw_temp < comfort_target + cfg.deadband_k
        and raw_temp - min(recent, default=raw_temp) >= cfg.deadband_k - 1e-9
        and state.cold_base_setpoint_c is None
        and dead_time_prediction > reserve_floor
        and forecast_excess > cfg.deadband_k + 1e-9
        and cfg.kp * forecast_excess >= 0.75 * grid - 1e-9
        and current - grid >= pi_low
        and current - grid
        >= (
            settled_floor_setpoint
            if settled_floor_setpoint is not None
            else reserve_floor
        )
        and (lower_room_c is None or lower_room_c >= target.floor_c)
        and (not previous.hold_offset or current - grid + 1e-9 >= hold)
    )
    if forecast_step:
        desired = current - grid
    if current is None:
        setpoint = _clamp(round(desired / grid) * grid, pi_low, pi_high)
        state.last_step_at = inp.now
        if reason == "hold":
            reason = "initialize_setpoint"
        return finish(Decision(hvac, setpoint, fan, reason, predicted))

    recovering = not strong and not low <= current <= high
    cold_catch_up = False
    if recovering:
        setpoint = _clamp(current, low, high)
    else:
        if (
            not (strong or cold or floor_rising)
            and on_grid
            and abs(desired - current) < 0.75 * grid
        ):
            return finish(Decision(hvac, held, fan, reason, predicted))
        if strong:
            # Round toward the current setting so the grid cannot amplify a reduction.
            desired = ceil((current - max(above, predicted_above)) / grid) * grid
            step_low, step_high = current - cfg.strong_max_step_c, current
        elif forecast_step:
            step_low, step_high = desired, current
        elif cold or floor_rising:
            desired = current + (grid if cold else cfg.step_c)
            if cold:
                if deeply_cold and _elapsed(inp.now, state.last_cold_at, 30):
                    desired = max(desired, min(cold_cap, current + 2 * grid))
                elif not deeply_cold:
                    cold_catch_up = current >= cold_cap
                    if not cold_catch_up:
                        desired = min(desired, cold_cap)
            step_low, step_high = current, desired
        else:
            if not (budget_step or floor_correction):
                desired = _clamp(round(desired / grid) * grid, pi_low, pi_high)
            step_low, step_high = current - grid, current + grid
        step_low = max(ceil(step_low / grid) * grid, low)
        step_high = min(floor(step_high / grid) * grid, high)
        if step_low > step_high:
            return finish(Decision(hvac, None, fan, "no_step_in_range", predicted))
        setpoint = _clamp(round(desired / grid) * grid, step_low, step_high)
    if setpoint == current:
        return finish(Decision(hvac, setpoint, fan, reason, predicted))
    if not (strong or recovering):
        if setpoint < current and (
            (not forecast_step and floor_reserve)
            # Residual heat after a large reduction can hide a floor deficit.
            or (
                not forecast_step
                and not _elapsed(inp.now, state.strong_at, SETTLED_STEP_MIN)
                and setpoint < reserve_floor
                and (lower_room_c is None or lower_room_c < target.floor_c)
            )
            # Keep setback reductions within one grid step of the room floor
            # unless the lower device setpoint has proven it can hold it.
            or (not budget_step and setpoint < target.floor_c - grid)
            or (
                recovery_learning_paused
                and not budget_step
                and setpoint < hold - (target.target_c - target.floor_c) - 0.1
            )
        ):
            return finish(Decision(hvac, held, fan, "floor_reserve", predicted))
        if setpoint > current and not (cold or floor_rising) and temp >= comfort_target:
            return finish(Decision(hvac, held, fan, reason, predicted))
        if (forecast_step or not (cold or floor_rising)) and not _elapsed(
            inp.now, state.last_step_at, cfg.dead_time_min
        ):
            return finish(Decision(hvac, held, fan, "response_pending", predicted))
        direction = "up" if setpoint > current else "down"
        confirm_evals = (
            max(2, cfg.confirm_evals) if forecast_step else cfg.confirm_evals
        )
        if not cold or forecast_step:
            _confirm_direction(previous, state, direction, confirm_evals)
        if setpoint > current and not _elapsed(
            inp.now, state.strong_at, cfg.up_after_strong_min
        ):
            return finish(Decision(hvac, held, fan, "after_strong", predicted))
        sustained_forecast = forecast_step and any(
            10 - latest[0] <= _age_minutes(inp.now, ts) <= cfg.trend_window_min
            for ts, _ in inp.temps
        )
        if (
            state.pending_count < confirm_evals
            and (forecast_step or not floor_rising)
            and not sustained_forecast
        ):
            if reason == "hold":
                reason = "confirm_step"
            return finish(Decision(hvac, held, fan, reason, predicted))
        if (
            cold
            and not forecast_step
            and (cold_catch_up or state.last_cold_at is not None)
        ):
            cold_trend = trend_k_per_min(inp.temps, inp.now, COLD_TREND_WINDOW_MIN)
            last_change = (
                state.last_step_at if cold_catch_up else None
            ) or state.last_cold_at
            if (
                not _elapsed(inp.now, last_change, cfg.cold_step_wait_min)
                or cold_trend is None
            ):
                return finish(
                    Decision(hvac, held, fan, "cold_response_pending", predicted)
                )
            if cold_trend > 0:
                recovery = (
                    max(raw_temp, recent_median) + cold_trend * COLD_TREND_WINDOW_MIN
                )
                if (
                    current >= cold_cap
                    or (not deeply_cold and not recovery_learning_paused)
                    or recovery >= target.floor_c - 0.1
                ):
                    return finish(
                        Decision(hvac, held, fan, "cold_response_pending", predicted)
                    )
                # A rising but deeply cold room gets at most one more grid step.
                setpoint = min(setpoint, floor((current + grid) / grid) * grid)
    if not strong and not _elapsed(
        inp.now, state.last_step_at, cfg.min_step_interval_min
    ):
        if reason == "hold":
            reason = "min_interval"
        return finish(
            Decision(
                hvac,
                current if recovering and on_grid else held,
                fan,
                reason,
                predicted,
            )
        )

    state.last_step_at = inp.now
    overshoot_before_step = None
    if setpoint < current:
        overshoot_before_step = state.overshoot_km
        state.overshoot_km = 0.0
    if strong:
        state.strong_at = inp.now
    cold_reason = (
        "cold_step" if cold and setpoint > current and not recovering else None
    )
    commit_cold_episode_on_step = cold_reason is not None
    if cold_reason:
        state.last_cold_at = inp.now
        if state.cold_base_setpoint_c is None:
            state.cold_base_setpoint_c = current
            state.cold_base_floor_c = target.floor_c
            state.cold_base_target_c = target.target_c
            state.cold_base_bucket_c = bucket_c
            if hold > hold_before_learning:
                state.hold_offset[bucket] = hold_before_learning - target.target_c
    elif setpoint > current and state.cold_base_setpoint_c is not None:
        commit_cold_episode_on_step = True
        _end_cold_episode(state)
    if reason == "hold":
        if recovering:
            reason = "clamp_recovery"
        elif cold_reason is not None:
            reason = cold_reason
        elif floor_rising and not (strong or forecast_step):
            reason = "rising_floor"
        elif setpoint < current:
            reason = "strong_down" if strong else "step_down"
        else:
            reason = "step_up"
    return finish(
        Decision(
            hvac,
            setpoint,
            fan,
            reason,
            predicted,
            cold_reason,
            overshoot_before_step,
            commit_cold_episode_on_step=commit_cold_episode_on_step,
        )
    )
