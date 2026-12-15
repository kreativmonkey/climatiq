"""AC optimizer executor -- AppDaemon app with a stdlib-only regulator.

Fetches a signed ``plan.json`` from the read-only planner, validates it and
applies it to the multi-split climate entities *only* inside hard guard rails.
All guard rails live here; a compromised planner can only act within them.

Layout:
- pure core (``validate_plan``, ``decide``, ``mode_transition``,
  ``classify_change``, state helpers): no AppDaemon, unit-testable;
- ``AcOptimizerExecutor``: thin AppDaemon adapter (I/O, timers, logging).

Deploy with the sibling room_regulator.py in the AppDaemon apps directory.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import threading
import traceback
import urllib.request
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import appdaemon.plugins.hass.hassapi as hass

from room_regulator import (
    COLD_TREND_WINDOW_MIN,
    SETTLED_TREND_MIN,
    RegulatorConfig,
    RoomInput,
    RoomState,
    RoomTarget,
    regulate,
    time_weighted_temperature,
)

UTC = timezone.utc
LOCAL_TZ = ZoneInfo("Europe/Berlin")
SCHEMAS = (1, 2)
MODES = ("aus", "schatten", "versuch")
MAINTENANCE_ENTITY = "input_boolean.ac_wartungsmodus"
ALLOWED_HVAC = ("heat", "off")
# modes in which a head drives the shared outdoor unit in cooling direction;
# no head may be switched to/kept on 'heat' commands while another one does
COOLING_HVAC = ("cool", "dry")
ALLOWED_FAN = ("auto", "20%", "40%", "60%", "80%", "100%")
FAN_LEVELS = ALLOWED_FAN[1:]
DEFAULT_QUIET = (22, 7, "40%")
HEAT_COMMAND_FIELDS = {"temperature", "fan_mode"}
HEAT_COMMAND_KEYS = {"hvac_mode"} | HEAT_COMMAND_FIELDS
REGULATOR_STAGGER_FIELDS = {
    "climate/set_temperature": "temperature",
    "climate/set_fan_mode": "fan_mode",
}
ROOM_TARGET_FIELDS = {"target_c", "floor_c", "fan_policy", "night"}
ROOM_TARGET_ALLOWED_KEYS = (
    ROOM_TARGET_FIELDS
    | HEAT_COMMAND_KEYS
    | {"legacy_hvac_mode", "in_set", "quiet", "recovery_floor_c"}
)
ALLOWED_FAN_POLICIES = ("normal", "fixed:1", "fixed:2", "fixed:3", "fixed:4", "fixed:5")
TV_ACTIVE_STATES = ("on", "playing", "paused", "idle")
TV_FAN_LIMIT = "20%"
PLAN_MODES = ("experiment", "shadow")
PLAN_KEYS = {
    "schema",
    "generated_at",
    "valid_until",
    "planner_version",
    "model_hashes",
    "mode",
    "block",
    "heads",
    "reason",
    "signature",
}
BLOCK_KEYS = {"id", "arm", "start", "end"}
MODEL_HASH_KEYS = {"thermal", "power"}
# planner arms: "<controller>/fan_<level>" chosen per block by Thompson sampling;
# the first four are the retired Latin-square arms (old plans stay readable)
JOINT_MPC_ARM = "mpc_joint"
SELECTION_ARM = "selection"
JOINT_ARMS = (JOINT_MPC_ARM, SELECTION_ARM)
DEFAULT_ARMS = (
    ("fan_auto", "fan_40", "fan_60", "price_shift")
    + JOINT_ARMS
    + tuple(
        f"{c}/fan_{f}"
        for c in ("regel", "mpc")
        + tuple(f"regel_keep_{mask:05b}" for mask in range(1, 32))
        for f in ("auto", "20", "40", "60", "80", "100")
    )
)
MAX_PLAN_BYTES = 64 * 1024
BAD_STATES = (None, "unavailable", "unknown", "")
TEMP_TOL = 0.05
# Match the format accepted by HA Core's valid_entity_id.
ENTITY_ID = re.compile(r"(?!.*__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)")


# --------------------------------------------------------------------------
# limits
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Limits:
    # device setpoint range of the units (HA min_temp/max_temp); comfort is
    # guarded on the room sensor (emergency_*), not by narrowing the setpoint
    setpoint_min: float = 16.0
    setpoint_max: float = 30.0
    setpoint_step: float = 0.5
    # "off" is accepted down to the emergency floor so a planner can let a room
    # coast through an expensive phase; below it the emergency rule heats
    off_min_room_temp: float = 21.0
    sensor_max_age_min: float = 30.0
    emergency_low: float = 21.0
    emergency_low_night: float = 20.0
    emergency_high: float = 23.5
    # heads without room sensor read return air, which runs warm while heating
    emergency_high_return_air: float = 25.0
    # A sensor near an indoor unit can read warm air for ~10 min after a heating
    # start; real overheating builds slowly, so "high" must hold this long
    emergency_high_minutes: float = 20.0
    fallback_low_temp: float = 22.5
    # fan for emergency heating and the no-plan baseline; units without a real
    # "auto" (KNX stores it as 20 %) need a fixed level or the read-back differs
    fallback_fan: str = "auto"
    exclusion_hours: float = 2.0
    rate_limit_min: float = 15.0
    regulator_step_min: float = 5.0
    stale_plan_min: float = 45.0
    baseline_temp: float = 22.0
    override_pause_hours: float = 4.0
    reconnect_grace_s: float = 180.0
    expected_window_s: float = 60.0
    max_clock_skew_min: float = 2.0
    max_plan_validity_min: float = 120.0


# Hard envelope for configurable limits. The contract values are the loose
# end: args may only TIGHTEN the guard rails; anything looser (or a typo) is
# rejected -> default + ERROR.
LIMIT_ENVELOPE = {
    "setpoint_min": (16.0, 23.5),
    "setpoint_max": (20.5, 30.0),
    "setpoint_step": (0.5, 1.0),
    "off_min_room_temp": (19.0, 24.0),
    "sensor_max_age_min": (5.0, 30.0),
    "emergency_low": (19.0, 22.0),
    "emergency_low_night": (20.0, 21.0),
    "emergency_high": (22.5, 23.5),
    "emergency_high_return_air": (22.5, 25.0),
    "emergency_high_minutes": (0.0, 30.0),
    "fallback_low_temp": (22.5, 23.0),
    "exclusion_hours": (2.0, 12.0),
    "rate_limit_min": (15.0, 120.0),
    "regulator_step_min": (5.0, 60.0),
    "stale_plan_min": (20.0, 45.0),
    "baseline_temp": (22.0, 22.5),
    "override_pause_hours": (4.0, 24.0),
    "reconnect_grace_s": (0.0, 300.0),
    "expected_window_s": (10.0, 300.0),
    "max_clock_skew_min": (0.0, 2.0),
    "max_plan_validity_min": (5.0, 120.0),
}

DEFAULT_STAGGER_S = 60.0
REGULATOR_TUNING_RANGES = {
    "kp": (0.0, 3.0),
    "ki_k_per_kh": (0.0, 2.0),
    "comfort_margin_k": (0.0, 1.0),
    "dead_time_min": (0.0, 60.0),
    "cold_step_wait_min": (0.0, 60.0),
    "deadband_k": (0.0, 2.0),
    "deadband_cold_k": (0.0, 2.0),
    "confirm_evals": (1, 6),
    "strong_over_k": (0.5, 5.0),
    "strong_trend_window_min": (1.0, 60.0),
    "strong_persist_min": (0.0, 30.0),
    "up_after_strong_min": (0.0, 60.0),
    "boost_margin_k": (0.0, 3.0),
    "rise_learn_pause_min": (0.0, 360.0),
    "reserve_margin_k": (0.0, 1.0),
    "overshoot_budget_km": (0.0, 240.0),
    "observation_window_s": (300.0, 3600.0),
    "stagger_s": (0.0, 300.0),
}


def regulator_tuning_from_args(
    raw,
) -> tuple[RegulatorConfig, float, list[str], list[str]]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return (
            RegulatorConfig(),
            DEFAULT_STAGGER_S,
            ["regulator_tuning must be a mapping, using defaults"],
            [],
        )
    errors = []
    warnings = []
    values = {}
    for name, value in raw.items():
        if name not in REGULATOR_TUNING_RANGES:
            warnings.append(f"unknown regulator_tuning.{name}, ignored")
            continue
        lo, hi = REGULATOR_TUNING_RANGES[name]
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            number = math.nan
        if (
            isinstance(value, bool)
            or not lo <= number <= hi
            or (name == "confirm_evals" and not number.is_integer())
        ):
            constraint = "integer " if name == "confirm_evals" else ""
            errors.append(
                f"regulator_tuning.{name}={value!r} must be {constraint}in [{lo:g}, {hi:g}], using default"
            )
            continue
        values[name] = int(number) if name == "confirm_evals" else number
    stagger_s = values.pop("stagger_s", DEFAULT_STAGGER_S)
    return RegulatorConfig(**values), stagger_s, errors, warnings


def _on_grid(t: float, lim: Limits) -> bool:
    steps = t / lim.setpoint_step
    return abs(steps - round(steps)) <= 1e-6


def limits_from_args(args: dict) -> tuple[Limits, list[str]]:
    """Build Limits from app args; values outside the envelope -> default."""
    errors: list[str] = []
    values = {}
    for f in fields(Limits):
        if f.name not in args:
            continue
        raw = args[f.name]
        if f.name == "fallback_fan":
            if raw in ALLOWED_FAN:
                values[f.name] = raw
            else:
                errors.append(
                    f"limit fallback_fan={raw!r} not a fan mode, using default"
                )
            continue
        lo, hi = LIMIT_ENVELOPE[f.name]
        try:
            val = float(raw)
        except (TypeError, ValueError, OverflowError):
            errors.append(f"limit {f.name}={raw!r} not numeric, using default")
            continue
        if isinstance(raw, bool) or not math.isfinite(val) or not lo <= val <= hi:
            errors.append(
                f"limit {f.name}={raw!r} outside [{lo}, {hi}] (may only tighten), "
                "using default"
            )
            continue
        if f.name == "setpoint_step" and val not in (0.5, 1.0):
            errors.append(
                f"limit setpoint_step={raw!r} must be 0.5 or 1.0, using default"
            )
            continue
        values[f.name] = val
    defaults = Limits()
    if values.get("setpoint_step") == 1.0:
        defaults = replace(defaults, setpoint_step=1.0, fallback_low_temp=23.0)
        if values.get("fallback_low_temp") == 22.5:
            values["fallback_low_temp"] = defaults.fallback_low_temp
    lim = replace(defaults, **values)
    temps = (lim.baseline_temp, lim.fallback_low_temp)
    if (
        lim.setpoint_min >= lim.setpoint_max
        or lim.emergency_low >= lim.emergency_high
        or not all(
            lim.setpoint_min <= t <= lim.setpoint_max and _on_grid(t, lim)
            for t in temps
        )
    ):
        errors.append(
            f"inconsistent limits, using defaults for {defaults.setpoint_step:g} K grid"
        )
        lim = defaults
    return lim, errors


# per-head overrides, e.g. a lower floor for a room that may cool when unused
HEAD_LIMIT_FIELDS = ("emergency_low", "off_min_room_temp")


def head_limits_from_args(raw, lim: Limits) -> tuple[dict, list[str]]:
    """head -> Limits with per-head overrides; invalid entries are dropped."""
    errors: list[str] = []
    out: dict = {}
    if not raw:
        return out, errors
    if not isinstance(raw, dict):
        return out, ["head_limits must be a mapping, ignored"]
    for head, cfg in raw.items():
        if not isinstance(cfg, dict) or set(cfg) - set(HEAD_LIMIT_FIELDS):
            errors.append(f"head_limits {head!r}: only {HEAD_LIMIT_FIELDS}, ignored")
            continue
        values = {}
        for name, raw_val in cfg.items():
            lo, hi = LIMIT_ENVELOPE[name]
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                val = math.nan
            if isinstance(raw_val, bool) or not lo <= val <= hi:
                errors.append(
                    f"head_limits {head}.{name}={raw_val!r} outside [{lo}, {hi}]"
                )
                break
            values[name] = val
        else:
            head_lim = replace(lim, **values)
            if head_lim.emergency_low >= head_lim.emergency_high:
                errors.append(f"head_limits {head}: inconsistent, ignored")
                continue
            out[head] = head_lim
    return out, errors


# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------


def to_iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).isoformat()


def parse_ts(value) -> datetime | None:
    """Parse an ISO timestamp; only timezone-aware values are accepted."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def minutes_since(ts: datetime | None, now: datetime) -> float | None:
    return None if ts is None else (now - ts).total_seconds() / 60.0


# --------------------------------------------------------------------------
# plan validation
# --------------------------------------------------------------------------


class PlanError(ValueError):
    pass


def canonical(obj: dict) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def sign_plan(obj: dict, key: bytes) -> str:
    """HMAC-SHA256 hex over the canonical JSON without ``signature``."""
    body = {k: v for k, v in obj.items() if k != "signature"}
    return hmac.new(key, canonical(body), hashlib.sha256).hexdigest()


def _no_dupes(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise PlanError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _reject_constant(name):
    raise PlanError(f"non-finite number {name}")


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def device_range(attrs, lim, explicit_step=None):
    """Intersect the installation envelope with a compatible HA device grid."""
    low, high = attrs.get("min_temp"), attrs.get("max_temp")
    step = attrs.get("target_temp_step", explicit_step)
    if (
        not all(_is_number(value) for value in (low, high, step))
        or low >= high
        or step not in (0.5, 1.0)
    ):
        raise ValueError("Missing or unsupported device range or temperature step")
    if low % step or lim.setpoint_step % step:
        raise ValueError("Device grid incompatible with configured temperature step")
    lower = (
        math.ceil(max(low, lim.setpoint_min) / lim.setpoint_step) * lim.setpoint_step
    )
    upper = (
        math.floor(min(high, lim.setpoint_max) / lim.setpoint_step) * lim.setpoint_step
    )
    if lower >= upper:
        raise ValueError("No compatible device range")
    return lower, upper


def _check_setpoint(t, lim: Limits) -> None:
    if type(t) not in (int, float):
        raise PlanError(f"temperature {t!r} not a number")
    if not lim.setpoint_min <= t <= lim.setpoint_max:
        raise PlanError(
            f"temperature {t} outside [{lim.setpoint_min}, {lim.setpoint_max}]"
        )
    if not _on_grid(t, lim):
        raise PlanError(f"temperature {t} not on {lim.setpoint_step} grid")


def _check_str(v, name: str, max_len: int) -> None:
    if not isinstance(v, str) or not v or len(v) > max_len:
        raise PlanError(f"{name} must be a non-empty string <= {max_len} chars")


def _check_room_target(name, h, profile=None):
    if (
        not isinstance(h, dict)
        or h.get("hvac_mode") != "heat"
        or not ROOM_TARGET_FIELDS <= h.keys() <= ROOM_TARGET_ALLOWED_KEYS
    ):
        raise PlanError(f"head {name}: missing or unknown room target fields")
    legacy = h.get("legacy_hvac_mode", "heat")
    if legacy not in ALLOWED_HVAC:
        raise PlanError(f"head {name}: legacy_hvac_mode must be heat or off")
    device_fields = h.keys() & HEAT_COMMAND_FIELDS
    if device_fields and (legacy == "off" or device_fields != HEAT_COMMAND_FIELDS):
        raise PlanError(f"head {name}: invalid legacy temperature/fan_mode fields")
    selection = "in_set" in h
    if selection and type(h["in_set"]) is not bool:
        raise PlanError(f"head {name}: in_set must be boolean")
    if "quiet" in h and (not selection or type(h["quiet"]) is not bool):
        raise PlanError(f"head {name}: quiet requires in_set and must be boolean")
    target, floor = h["target_c"], h["floor_c"]
    if type(target) not in (int, float) or not 19.5 <= target <= 23.0 or target % 0.5:
        raise PlanError(f"head {name}: target_c must be 19.5–23.0 on the 0.5 grid")
    effective_floor = h.get("recovery_floor_c", floor)
    if (
        type(floor) not in (int, float)
        or type(effective_floor) not in (int, float)
        or not 19.0 <= floor <= effective_floor
        or not target - 1.0 <= effective_floor <= target
        or (
            "recovery_floor_c" in h
            and (h.get("in_set") is not True or floor >= effective_floor)
        )
    ):
        raise PlanError(
            f"head {name}: invalid floor_c or recovery_floor_c for room target"
        )
    if h["fan_policy"] not in ALLOWED_FAN_POLICIES:
        raise PlanError(f"head {name}: fan_policy {h['fan_policy']!r} not allowed")
    if type(h["night"]) is not bool:
        raise PlanError(f"head {name}: night must be boolean")
    if h["night"] and not selection and not (profile or {}).get("legacy_night"):
        raise PlanError(f"head {name}: legacy night mode is not enabled")


def validate_plan(
    raw: bytes,
    key: bytes | None,
    now: datetime,
    lim: Limits,
    known_heads,
    known_arms=DEFAULT_ARMS,
    last_generated_at: datetime | None = None,
) -> dict:
    """Return the validated plan dict or raise PlanError.

    Any violation rejects the WHOLE plan (no clamping, no partial apply).
    """
    if not key or len(key) < 32:
        raise PlanError("no usable HMAC key configured (need >= 32 bytes)")
    if len(raw) > MAX_PLAN_BYTES:
        raise PlanError(f"plan too large ({len(raw)} bytes)")
    try:
        obj = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_dupes,
            parse_constant=_reject_constant,
        )
    except PlanError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise PlanError(f"invalid JSON: {exc}") from None
    if not isinstance(obj, dict):
        raise PlanError("plan is not a JSON object")

    # 1. authenticity first -- nothing else is trusted before this
    sig = obj.get("signature")
    if not isinstance(sig, str) or len(sig) != 64:
        raise PlanError("missing or malformed signature")
    if not hmac.compare_digest(sign_plan(obj, key), sig.lower()):
        raise PlanError("bad signature")

    # 2. schema / known fields
    keys = set(obj)
    if not PLAN_KEYS <= keys <= PLAN_KEYS | {"ems_lease"}:
        extra, missing = (
            sorted(keys - PLAN_KEYS - {"ems_lease"}),
            sorted(PLAN_KEYS - keys),
        )
        raise PlanError(f"field mismatch: unknown={extra} missing={missing}")
    schema = obj["schema"]
    if type(schema) is not int or schema not in SCHEMAS:
        raise PlanError(f"unsupported schema {schema!r}")

    # 3. freshness
    gen = parse_ts(obj["generated_at"])
    until = parse_ts(obj["valid_until"])
    if gen is None or until is None:
        raise PlanError("generated_at/valid_until not tz-aware ISO timestamps")
    if gen > now + timedelta(minutes=lim.max_clock_skew_min):
        raise PlanError(f"generated_at {obj['generated_at']} is in the future")
    if until <= now:
        raise PlanError(f"plan expired (valid_until {obj['valid_until']})")
    if until <= gen:
        raise PlanError("valid_until not after generated_at")
    if until - gen > timedelta(minutes=lim.max_plan_validity_min):
        raise PlanError("validity window too long")
    if last_generated_at is not None and gen < last_generated_at:
        raise PlanError("plan older than last accepted plan (replay?)")

    # 4. metadata
    _check_str(obj["planner_version"], "planner_version", 200)
    _check_str(obj["reason"], "reason", 500)
    hashes = obj["model_hashes"]
    if not isinstance(hashes, dict) or not set(hashes) <= MODEL_HASH_KEYS:
        raise PlanError("model_hashes must be an object with keys thermal/power")
    for k, v in hashes.items():
        _check_str(v, f"model_hashes.{k}", 128)
    if obj["mode"] not in PLAN_MODES:
        raise PlanError(f"unknown plan mode {obj['mode']!r}")
    block = obj["block"]
    if not isinstance(block, dict) or set(block) != BLOCK_KEYS:
        raise PlanError("block must have exactly id/arm/start/end")
    for k in BLOCK_KEYS:
        _check_str(block[k], f"block.{k}", 120)
    if block["arm"] not in known_arms:
        raise PlanError(f"unknown arm {block['arm']!r}")
    if "ems_lease" in obj and (
        obj["ems_lease"] is not True or schema != 2 or block["arm"] != SELECTION_ARM
    ):
        raise PlanError("ems_lease is only valid on schema-2 selection plans")
    if parse_ts(block["start"]) is None or parse_ts(block["end"]) is None:
        raise PlanError("block start/end not tz-aware ISO timestamps")

    # 5. heads -- the safety-relevant part
    heads = obj["heads"]
    if not isinstance(heads, dict):
        raise PlanError("heads must be an object")
    unknown = sorted(set(heads) - set(known_heads))
    if unknown:
        raise PlanError(f"unknown head(s) {unknown}")
    missing = sorted(set(known_heads) - set(heads))
    if missing:
        raise PlanError(f"plan must cover all managed heads, missing {missing}")
    for name, h in heads.items():
        if name not in known_heads:
            raise PlanError(f"unknown head {name!r}")
        if not isinstance(h, dict):
            raise PlanError(f"head {name}: not an object")
        mode = h.get("hvac_mode")
        if mode not in ALLOWED_HVAC:
            raise PlanError(f"head {name}: hvac_mode {mode!r} not allowed")
        if mode == "off":
            if set(h) != {"hvac_mode"}:
                raise PlanError(f"head {name}: 'off' takes no other fields")
            continue
        fields = set(h)
        if schema == 2 and fields & ROOM_TARGET_FIELDS:
            _check_room_target(
                name, h, known_heads[name] if isinstance(known_heads, dict) else None
            )
        elif fields != HEAT_COMMAND_KEYS:
            raise PlanError(
                f"head {name}: heat needs exactly hvac_mode/temperature/fan_mode"
            )
        if "temperature" in h:
            try:
                _check_setpoint(h["temperature"], lim)
            except PlanError as exc:
                raise PlanError(f"head {name}: {exc}") from None
        if "fan_mode" in h and h["fan_mode"] not in ALLOWED_FAN:
            raise PlanError(f"head {name}: fan_mode {h['fan_mode']!r} not allowed")
    return obj


# --------------------------------------------------------------------------
# persisted state
# --------------------------------------------------------------------------


def default_state(now: datetime) -> dict:
    return {
        "version": 1,
        "started_at": to_iso(now),
        "last_mode": None,
        "snapshot": None,  # {"created_at", "states": {entity: {...}}}
        "paused": {},  # head -> until iso (manual override)
        "excluded": {},  # head -> until iso (comfort emergency)
        "last_mode_change": {},  # head -> confirmed HVAC mode transition time
        "selection_room_values": {},  # head -> last numeric dedicated room observation
        "room_sensor_reports": {},  # entity -> last valid value and HA report timestamp
        "sensor_fallback": {},  # heads switched from off to heat for a stale room sensor
        "last_change": {},  # head -> iso of last actuation (rate limit)
        "room_regulator": {},  # head -> RoomState.to_json()
        "regulator_stagger_at": None,  # last attempted setpoint or fan command
        "regulator_stagger_cold": False,
        "room_targets": {},  # head -> last accepted room target
        "regulator_readback": {},  # head -> setpoint sent for next evaluation
        "regulator_setpoints": {},  # head -> last regulator setpoint, including after verification
        "regulator_readback_mismatch_until": {},  # head -> next time a mismatch can be logged
        "regulator_error_until": {},  # head -> next time an error can be logged
        "expected": {},  # head -> {field: value, "until": iso}
        "last_valid_plan_at": None,
        "last_plan_generated_at": None,
        "baseline_done": [],
        "plan_mode": None,  # mode of the last accepted plan
        "return_air": {},  # head -> {"value", "ts"}: last current_temperature change
        "restore_attempts": 0,  # restores whose read-back ran and failed
        "previous_snapshot": None,  # replaced leftover snapshot (manual recovery)
        "pending": {},  # key -> {"checks", "commit", "on_fail", "due"}: read-back
        "pause_versions": {},  # head -> latest pause ISO, retained after release
        "emergency": {},  # head -> {"attempts", "last_attempt", "gave_up"}
        "high_since": {},  # head -> iso of the first reading above the high limit
        "restore_at": None,
        "ad_user_id": None,
        "last_actions": [],
        "tv_quiet": False,
    }


def load_state(path: str, now: datetime) -> tuple[dict, str | None]:
    """Load persisted state; on missing/corrupt file return defaults + note."""
    base = default_state(now)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return base, None
    except (OSError, ValueError) as exc:
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
        return base, f"state file unreadable ({exc}); moved aside, starting fresh"
    if not isinstance(data, dict):
        return base, "state file is not an object; starting fresh"
    for k, v in base.items():
        if k not in data or type(data[k]) is not type(v) and v is not None:
            data[k] = v
    return data, None


def save_state(path: str, state: dict) -> None:
    """Atomic write: temp file in same dir, fsync, rename."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".ac_opt_", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _active_until(table: dict, head: str, now: datetime) -> datetime | None:
    until = parse_ts(table.get(head))
    return until if until is not None and until > now else None


def _stagger_until(state: dict, now: datetime, stagger_s: float) -> datetime | None:
    last = parse_ts(state.get("regulator_stagger_at"))
    if last is None:
        return None
    if last > now:
        last = now
        state["regulator_stagger_at"] = to_iso(now)
    return last + timedelta(seconds=stagger_s)


def expire(state: dict, now: datetime) -> None:
    for table in ("paused", "excluded"):
        for head in list(state[table]):
            if _active_until(state[table], head, now) is None:
                del state[table][head]
    for head in list(state["expected"]):
        if (parse_ts(state["expected"][head].get("until")) or now) <= now:
            del state["expected"][head]


# --------------------------------------------------------------------------
# decision core
# --------------------------------------------------------------------------


def _temp_eq(a, b) -> bool:
    return _is_number(a) and _is_number(b) and abs(a - b) <= TEMP_TOL


def _rounded_setpoint_matches(commanded, reported) -> bool:
    return (
        _is_number(commanded)
        and _is_number(reported)
        and 0 < abs(commanded - reported) < 1.0
        and reported == math.floor(commanded + 0.5)
    )


def _readback_mismatch(head, commanded, reported):
    return {
        "kind": "regulator_readback_mismatch",
        "head": head,
        "commanded_c": commanded,
        "reported_c": reported,
    }


def build_calls(entity: str, current: dict, target: dict) -> list:
    """Service calls to move ``current`` to ``target``; order mode, temp, fan."""
    calls = []
    if current.get("hvac_mode") != target["hvac_mode"]:
        calls.append(
            (
                "climate/set_hvac_mode",
                {"entity_id": entity, "hvac_mode": target["hvac_mode"]},
            )
        )
    if target["hvac_mode"] == "heat":
        if target.get("temperature") is not None and not _temp_eq(
            current.get("temperature"), target["temperature"]
        ):
            calls.append(
                (
                    "climate/set_temperature",
                    {"entity_id": entity, "temperature": target["temperature"]},
                )
            )
        if (
            target.get("fan_mode") is not None
            and current.get("fan_mode") != target["fan_mode"]
        ):
            calls.append(
                (
                    "climate/set_fan_mode",
                    {"entity_id": entity, "fan_mode": target["fan_mode"]},
                )
            )
    return calls


def _target(hvac: str, temp: float | None = None, fan: str | None = None) -> dict:
    if hvac == "off":
        return {"hvac_mode": "off"}
    return {"hvac_mode": hvac, "temperature": temp, "fan_mode": fan}


def state_matches(cur: dict | None, target: dict) -> bool:
    """True if ``cur`` (climate_view) already satisfies ``target``."""
    if cur is None or cur.get("hvac_mode") != target.get("hvac_mode"):
        return False
    if target["hvac_mode"] == "off":
        return True
    if target.get("temperature") is not None and not _temp_eq(
        cur.get("temperature"), target["temperature"]
    ):
        return False
    return target.get("fan_mode") is None or cur.get("fan_mode") == target["fan_mode"]


MAX_EMERGENCY_ATTEMPTS = 3
EMERGENCY_RETRY_MIN = 10.0
MAX_RESTORE_ATTEMPTS = 3
RESTORE_RETRY_MIN = 2.0


def apply_commit(state: dict, commit: dict | None) -> dict:
    """Apply markers of an action once it has (provably) taken effect.

    on_call (service calls returned):  {"last_change": [head, iso]}
    on_verify (read-back confirmed):   {"excluded": [head, iso]},
        {"emergency_done": head}, {"baseline_done": head}, {"restore_done": True}
    on_fail (read-back ran, mismatch): {"restore_unconfirmed": True}
    """
    st = copy.deepcopy(state)
    for key, val in (commit or {}).items():
        if key == "last_change":
            st["last_change"][val[0]] = val[1]
        elif key == "last_mode_change":
            st.setdefault("last_mode_change", {})[val[0]] = val[1]
        elif key == "sensor_fallback":
            if val[1]:
                st["sensor_fallback"][val[0]] = True
            else:
                st["sensor_fallback"].pop(val[0], None)
        elif key == "excluded":
            st["excluded"][val[0]] = val[1]
        elif key == "emergency_done":
            st["emergency"].pop(val, None)
        elif key == "baseline_done" and val not in st["baseline_done"]:
            st["baseline_done"].append(val)
        elif key == "restore_done":
            st["snapshot"] = None
            st["restore_attempts"] = 0
            st["restore_at"] = None
        elif key == "restore_unconfirmed" and st.get("snapshot"):
            st["restore_attempts"] += 1
            if st["restore_attempts"] >= MAX_RESTORE_ATTEMPTS:
                st["snapshot"]["restore_failed"] = True
    return st


def actuation_allowed(mode: str | None, plan: dict | None, state: dict) -> bool:
    """Helper must be 'versuch' and the planner must not be in shadow mode.

    The plan mode comes from the current plan, else from the last accepted
    plan (persisted): a shadow planner that goes silent stays hands-off.
    """
    plan_mode = plan["mode"] if plan is not None else state.get("plan_mode")
    return mode == "versuch" and plan_mode != "shadow"


def tv_fan(fan: str | None) -> str | None:
    if fan == "auto":
        fan = "20%"
    if fan not in ALLOWED_FAN:
        return fan
    return min(fan, TV_FAN_LIMIT, key=ALLOWED_FAN.index)


def cap_room_fan(fan, room):
    inp, fans = room
    requested = "20%" if fan == "auto" else fan
    allowed = FAN_LEVELS[: FAN_LEVELS.index(requested) + 1]
    return next(
        (f for f in reversed(fans[: inp.max_fan_level]) if f in allowed),
        None,
    )


def regulator_error(head, exc):
    return {
        "kind": "regulator_error",
        "head": head,
        "error": f"{type(exc).__name__}: {exc}",
    }


def room_command(
    st, head, ph, room, lim, cfg, value, dry_run, decisions, strong_warm_anchor=False
):
    inp, fans = room
    control_temp = time_weighted_temperature(
        inp.temps, inp.now, cfg.observation_window_s
    )
    inp = replace(inp, control_temp_c=control_temp)
    if dry_run or head in st["emergency"]:
        inp = replace(inp, learning_allowed=False)
    rs = RoomState.from_json(st["room_regulator"].get(head, {}))
    cfg = replace(
        cfg,
        step_c=lim.setpoint_step,
        grid_c=lim.setpoint_step,
        min_step_interval_min=lim.regulator_step_min,
        stale_after_min=lim.sensor_max_age_min,
        strong_warm_anchor=strong_warm_anchor,
    )
    target = RoomTarget(
        ph["target_c"],
        ph.get("recovery_floor_c", ph["floor_c"]),
        ph["hvac_mode"],
        ph["fan_policy"],
    )
    proposal, updated = regulate(cfg, target, inp, rs)
    decision = asdict(proposal)
    overshoot_before_step = decision.pop("overshoot_before_step_km")
    commit_cold_episode_on_step = decision.pop("commit_cold_episode_on_step")
    if proposal.cold_reason is None:
        decision.pop("cold_reason")
    entry = {
        "kind": "regulator",
        "dry_run": dry_run,
        "head": head,
        "predicted_c": decision.pop("predicted_c"),
        "evaluation": decision.pop("evaluation"),
        "decision": decision,
        "target": ph,
        "current_setpoint_c": inp.setpoint_c,
        "current_fan_level": inp.fan_level,
        "room_temp_c": value,
        "control_temp_c": control_temp,
    }
    result = None
    if not dry_run:
        # A proposal alone must not start a step interval or a fan boost.
        observed = updated
        if proposal.fan_level != inp.fan_level:
            observed = replace(
                updated, boost_since=rs.boost_since, boost_ended_at=rs.boost_ended_at
            )
        if commit_cold_episode_on_step:
            observed = replace(
                observed,
                cold_base_setpoint_c=rs.cold_base_setpoint_c,
                cold_base_floor_c=rs.cold_base_floor_c,
                cold_base_target_c=rs.cold_base_target_c,
                cold_base_bucket_c=rs.cold_base_bucket_c,
                cold_unwinding=rs.cold_unwinding,
                cold_above_floor_at=rs.cold_above_floor_at,
                cold_flat_at=rs.cold_flat_at,
                unwind_trial=rs.unwind_trial,
            )
        fan = fans[proposal.fan_level - 1] if proposal.fan_level else None
        temp = proposal.setpoint_c
        if proposal.predicted_c is None or temp is not None and not _on_grid(temp, lim):
            temp = None
        result = _target(proposal.hvac, temp, fan), updated.to_json()
        st["room_regulator"][head] = replace(
            observed,
            last_step_at=rs.last_step_at,
            strong_at=rs.strong_at,
            last_cold_at=rs.last_cold_at,
            overshoot_km=(
                observed.overshoot_km
                if overshoot_before_step is None
                else overshoot_before_step
            ),
        ).to_json()
    decisions.append(entry)
    return result


def decide(
    *,
    mode: str | None,
    plan: dict | None,
    heads: dict,
    climate: dict,
    sensors: dict,
    now: datetime,
    state: dict,
    lim: Limits,
    head_lim: dict | None = None,
    tv_quiet: bool = False,
    joint_only: bool = False,
    rooms: dict | None = None,
    dry_run: bool = True,
    selected_heads: set[str] | None = None,
    verify_delay_s: int = 15,
    regulator_cfg: RegulatorConfig = RegulatorConfig(),
    stagger_s: float = DEFAULT_STAGGER_S,
) -> tuple[list, list, dict]:
    """Pure decision step.

    heads:   head -> {"climate": entity_id, "sensor": entity_id|None}
    climate: head -> {"hvac_mode", "temperature", "fan_mode"} or None (unavailable)
    sensors: head -> {"value": float|None, "age_min": float|None}
    plan:    a plan that passed validate_plan and whose valid_until > now, or None
    Returns (actions, decisions, new_state). Each action is
    {"head", "entity_id", "kind", "reason", "target", "calls", "on_call",
    "on_verify"}; the caller applies on_call/on_verify via apply_commit only
    after the calls returned / the read-back confirmed the target.
    """
    st = copy.deepcopy(state)
    if joint_only and plan is not None and plan["block"]["arm"] not in JOINT_ARMS:
        plan = None
    expire(st, now)
    actions: list = []
    decisions: list = []
    regulator_priorities: dict[str, tuple[int, float]] = {}
    if not actuation_allowed(mode, plan, st):
        for room_state in st["room_regulator"].values():
            room_state.pop("last_integrated_at", None)
            room_state.pop("last_overshoot_at", None)
        return actions, decisions, st

    ref = parse_ts(st.get("last_valid_plan_at")) or parse_ts(st.get("started_at"))
    plan_age = minutes_since(ref, now)
    stale = plan_age is not None and plan_age >= lim.stale_plan_min
    baseline = _target("heat", lim.baseline_temp, lim.fallback_fan)

    def note(head, kind, reason):
        decisions.append({"head": head, "kind": kind, "reason": reason})

    # shared outdoor unit: modes of ALL heads (paused/excluded included)
    cooling = sorted(
        h for h in heads if (climate.get(h) or {}).get("hvac_mode") in COOLING_HVAC
    )

    def mode_conflict(head, kind, target, reason) -> bool:
        others = [h for h in cooling if h != head]
        if target["hvac_mode"] != "heat" or not others:
            return False
        note(
            head,
            "mode_conflict",
            f"{kind} heat not sent: {', '.join(others)} cooling "
            f"(shared outdoor unit); {reason}",
        )
        return True

    for head in sorted(heads):
        if selected_heads is not None and head not in selected_heads:
            continue
        entity = heads[head]["climate"]
        hl = (head_lim or {}).get(head, lim)
        quiet = tv_quiet and heads[head].get("tv_head") is True
        ph = plan["heads"][head] if plan is not None else None
        legacy_mode = (
            ph.get("legacy_hvac_mode", ph["hvac_mode"]) if ph is not None else None
        )
        goal = ph if ph and "target_c" in ph else None
        cached = st["room_targets"].get(head) if plan is None else None
        room = (rooms or {}).get(head)
        if room is not None and cached is not None and not stale:
            goal = cached
        low = (
            lim.emergency_low_night
            if heads[head].get("legacy_night") and (goal or {}).get("night")
            else hl.emergency_low
        )
        if goal is not None and "in_set" in goal and goal["floor_c"] < 21.5:
            low = max(19.0, min(hl.emergency_low, goal["floor_c"] - 0.5))
        if room is not None and not dry_run and head in st["regulator_readback"]:
            step_at = parse_ts(st["room_regulator"].get(head, {}).get("last_step_at"))
            if step_at is None or now - step_at >= timedelta(seconds=verify_delay_s):
                expected = st["regulator_readback"].pop(head)
                if not _temp_eq(expected, room[0].setpoint_c):
                    decisions.append(
                        _readback_mismatch(head, expected, room[0].setpoint_c)
                    )
        live = (
            room is not None
            and not dry_run
            and (goal is not None or cached is not None)
        )
        paused = _active_until(st["paused"], head, now)
        excluded = _active_until(st["excluded"], head, now) is not None
        cur = climate.get(head)
        room_state = st["room_regulator"].get(head, {})
        if not live or goal is None or paused or excluded or cur is None:
            # No eligible interval is available when the room next resumes.
            room_state.pop("last_integrated_at", None)
            room_state.pop("last_overshoot_at", None)
        if paused:
            room_state.pop("last_cold_at", None)
            room_state.pop("cold_base_setpoint_c", None)
            room_state.pop("cold_base_floor_c", None)
            room_state.pop("cold_base_target_c", None)
            room_state.pop("cold_base_bucket_c", None)
            room_state.pop("cold_unwinding", None)
            room_state.pop("cold_above_floor_at", None)
            room_state.pop("cold_flat_at", None)
            continue  # manual override: hands off
        if cur is None:
            note(head, "skip", "climate entity unavailable")
            continue
        s = sensors.get(head) or {}
        value, age = s.get("value"), s.get("age_min")
        last_room_value = value
        if goal is not None and "in_set" in goal and heads[head].get("sensor"):
            last_room_values = st.setdefault("selection_room_values", {})
            if _is_number(value):
                last_room_values[head] = value
            last_room_value = last_room_values.get(head)
        out_of_set = goal is not None and goal.get("in_set") is False
        if out_of_set:
            age = s.get("reported_age_min", age)
        fresh = (
            _is_number(value) and age is not None and 0 <= age <= lim.sensor_max_age_min
        )
        high = (
            lim.emergency_high
            if heads[head].get("sensor")
            else lim.emergency_high_return_air
        )

        kind = reason = target = None
        on_verify: dict = {}
        recovering = (
            excluded
            and fresh
            and heads[head].get("sensor")
            and value <= lim.baseline_temp
            and (
                cur.get("hvac_mode") == "off"
                or st["emergency"].get(head, {}).get("direction") == "heat"
            )
        )
        # comfort emergency (bypasses rate limit, ignores plan and exclusion:
        # the exclusion only holds back regular plan commands)
        if fresh:
            if value < low or recovering:
                st["high_since"].pop(head, None)
                kind = "emergency"
                fan = tv_fan(lim.fallback_fan) if quiet else lim.fallback_fan
                if live:
                    fan = cap_room_fan(fan, room)
                target = _target("heat", lim.fallback_low_temp, fan)
                if recovering:
                    reason = f"comfort recovery during exclusion: room {value:.1f} <= {lim.baseline_temp}"
                else:
                    reason = f"room {value:.1f} < {low}"
            elif value > high and cur.get("hvac_mode") != "off":
                since = st["high_since"].setdefault(head, to_iso(now))
                held = minutes_since(parse_ts(since), now) or 0.0
                if held >= lim.emergency_high_minutes:
                    kind = "emergency"
                    # off, not a low setpoint: the units regulate on their own
                    # return air, which reads cooler than the room
                    target = _target("off")
                    reason = f"room {value:.1f} > {high} for {held:.0f} min"
                else:
                    note(
                        head,
                        "high_wait",
                        f"room {value:.1f} > {high} for {held:.0f} min",
                    )
            else:
                st["emergency"].pop(head, None)  # condition cleared: new episode
                st["high_since"].pop(head, None)
        else:
            st["high_since"].pop(head, None)
        ep = st["emergency"].get(head)
        if kind == "emergency" or ep:
            room_state.pop("last_integrated_at", None)
            room_state.pop("last_overshoot_at", None)
        if kind == "emergency" and ep and ep.get("direction") != target["hvac_mode"]:
            ep = None
            st["emergency"].pop(head, None)
        if ep and ep.get("gave_up"):
            continue  # unconfirmed emergency: stop sending until cleared/mode change
        if kind == "emergency":
            until = to_iso(now + timedelta(hours=lim.exclusion_hours))
            on_verify = {"emergency_done": head}
            if not recovering:
                on_verify["excluded"] = [head, until]
            if not build_calls(entity, cur, target):
                if not excluded:  # an active exclusion is not extended
                    st = apply_commit(st, on_verify)  # already at fallback
                continue
            if mode_conflict(head, kind, target, reason):
                continue
            if f"head:{head}" in st["pending"]:
                continue  # last attempt not yet read back
            ep = ep or {"attempts": 0, "last_attempt": None, "gave_up": False}
            ep["direction"] = target["hvac_mode"]
            last_try = parse_ts(ep.get("last_attempt"))
            if ep["attempts"] >= MAX_EMERGENCY_ATTEMPTS:
                ep["gave_up"] = True
                st["emergency"][head] = ep
                note(
                    head,
                    "emergency_failed",
                    f"{reason}; {ep['attempts']} attempts unconfirmed -> "
                    "no further commands to this head until it clears",
                )
                continue
            if last_try is not None and now - last_try < timedelta(
                minutes=EMERGENCY_RETRY_MIN
            ):
                continue
            # an attempt counts when issued (even if the call then raises)
            ep["attempts"] += 1
            ep["last_attempt"] = to_iso(now)
            st["emergency"][head] = ep
            exclusion_note = (
                "keep existing exclusion"
                if recovering
                else f"exclude until {until} once set"
            )
            note(
                head,
                "emergency",
                f"{reason}; attempt {ep['attempts']}, {exclusion_note}",
            )
        room_update = None
        selection_recovery = False
        if kind is None:
            if excluded:
                continue
            if (
                fresh
                and cur["hvac_mode"] == "off"
                and st["expected"].get(head, {}).get("hvac_mode") != "heat"
            ):
                st["sensor_fallback"].pop(head, None)
            if out_of_set:
                selection_fresh = bool(heads[head].get("sensor")) and fresh
                off = cur["hvac_mode"] == "off"
                can_switch_off = not goal.get("quiet") or head in st["sensor_fallback"]
                if selection_fresh and (
                    (off and value >= goal["floor_c"])
                    or (can_switch_off and value >= goal["target_c"])
                ):
                    room_state.pop("last_integrated_at", None)
                    room_state.pop("last_overshoot_at", None)
                    if off:
                        continue
                    kind, target, reason = (
                        "selection_off",
                        _target("off"),
                        "room reached reserve target",
                    )
                selection_recovery = (
                    bool(heads[head].get("sensor"))
                    and _is_number(last_room_value)
                    and last_room_value < goal["floor_c"]
                )
            elif (
                head in st["sensor_fallback"]
                and live
                and goal is not None
                and fresh
                and value
                >= max(
                    hl.off_min_room_temp, goal.get("recovery_floor_c", goal["floor_c"])
                )
            ):
                # Check whether the regulator would have kept the unit off.
                inp, _ = room
                smoothed = time_weighted_temperature(
                    inp.temps, now, regulator_cfg.observation_window_s
                )
                if value >= goal["target_c"] and (
                    smoothed is None or smoothed >= goal["target_c"]
                ):
                    kind, target, reason = (
                        "sensor_recovered",
                        _target("off"),
                        "room sensor fresh; restore previous off mode",
                    )
            if kind is None and room is not None and goal is not None:
                try:
                    result = room_command(
                        st,
                        head,
                        goal,
                        room,
                        lim,
                        regulator_cfg,
                        value,
                        dry_run,
                        decisions,
                        strong_warm_anchor=heads[head].get("strong_warm_anchor")
                        is True,
                    )
                except Exception as exc:
                    decisions.append(regulator_error(head, exc))
                    live, result = False, None
                if result is not None:
                    target, room_update = result
                    entry = decisions[-1]
                    kind = "regulator"
                    reason = entry["decision"]["reason"]
                    if reason == "stale_sensor" and target["hvac_mode"] == "off":
                        if cur["hvac_mode"] != "off":
                            continue
                        kind, target = "off_refused", baseline
                        reason = (
                            "room sensor stale/unavailable; unit is off -> baseline"
                        )
                    if out_of_set and selection_recovery:
                        if reason != "stale_sensor" and selection_fresh:
                            reason = f"below selection floor; {reason}"
                        target = _target(
                            "heat",
                            target.get("temperature") or baseline["temperature"],
                            "20%",
                        )
            if kind is None and out_of_set:
                step = lim.setpoint_step
                setpoint = math.ceil(goal["target_c"] / step) * step
                target = _target(
                    "heat", min(hl.setpoint_max, max(hl.setpoint_min, setpoint)), "20%"
                )
                kind, reason = "selection_heat", "selection room target"
            if (
                kind is None
                and ph is not None
                and not live
                and (legacy_mode == "off" or HEAT_COMMAND_FIELDS <= ph.keys())
            ):
                kind = "plan"
                reason = f"plan {plan['block']['arm']}: {plan['reason']}"
                target = _target(legacy_mode, ph.get("temperature"), ph.get("fan_mode"))
            elif kind is None and ph is not None and "target_c" in ph:
                kind, target, reason = (
                    "baseline",
                    baseline,
                    "room target without device command",
                )
            elif (
                kind is None
                and stale
                and (not joint_only or live)
                and head not in st["baseline_done"]
            ):
                kind, target = "baseline", baseline
                reason = f"no valid plan for {plan_age:.0f} min"
                on_verify = {"baseline_done": head}
            if kind is None:
                continue
            if (
                kind not in ("regulator", "selection_off")
                and target["hvac_mode"] == "off"
                and not (fresh and value >= hl.off_min_room_temp)
            ):
                why = (
                    f"room {value:.1f} < {hl.off_min_room_temp}"
                    if fresh
                    else "room sensor stale/unavailable"
                )
                if (
                    cur.get("hvac_mode") == "off"
                    and not heads[head].get("sensor")
                    and not fresh
                ):
                    note(
                        head,
                        "off_held",
                        "return-air stale: keep already off head off",
                    )
                    continue
                if cur.get("hvac_mode") == "off" and not joint_only:
                    kind, target = "off_refused", baseline
                    reason = f"'off' refused ({why}); unit is off -> baseline"
                else:
                    note(
                        head,
                        "off_refused",
                        f"'off' refused ({why}); keep current mode",
                    )
                    continue
        if target["hvac_mode"] == "heat":
            fan = target.get("fan_mode")
            if live and kind not in ("plan", "regulator", "emergency"):
                capped = cap_room_fan(fan, room)
            else:
                capped = tv_fan(fan) if quiet else fan
            if capped != fan:
                limit = "TV fan limit" if quiet else "fan limit"
                reason += f"; {limit} {fan} -> {capped}"
                target = {**target, "fan_mode": capped}
        if (
            kind != "emergency"
            and not out_of_set
            and not heads[head].get("sensor")
            and not fresh
            and cur.get("hvac_mode") == "off"
        ):
            note(head, "off_held", "return-air stale: keep already off head off")
            continue
        calls = build_calls(entity, cur, target)
        if not calls:  # already there: markers can be set right away
            st = apply_commit(st, on_verify)
            continue
        if kind != "emergency" and mode_conflict(head, kind, target, reason):
            continue
        restore_off = (
            head in st["sensor_fallback"] and fresh and target["hvac_mode"] == "off"
        )
        if restore_off:
            on_verify["sensor_fallback"] = [head, False]
        changing_mode = cur.get("hvac_mode") != target["hvac_mode"]
        last_mode = parse_ts(st.get("last_mode_change", {}).get(head))
        if (
            kind != "emergency"
            and not selection_recovery
            and not restore_off
            and changing_mode
            and last_mode is not None
            and now - last_mode < timedelta(minutes=30)
        ):
            note(head, "mode_dwell", f"{kind} mode change deferred: minimum 30 minutes")
            continue
        if changing_mode:
            on_verify["last_mode_change"] = [head, to_iso(now)]
        last = parse_ts(st["last_change"].get(head))
        interval = (
            lim.regulator_step_min
            if kind == "regulator" and not changing_mode
            else lim.rate_limit_min
        )
        if (
            kind != "emergency"
            and not selection_recovery
            and not restore_off
            and last is not None
            and now - last < timedelta(minutes=interval)
        ):
            note(head, "rate_limited", f"{kind} change deferred: {reason}")
            if kind != "regulator" or changing_mode:
                continue
            inp, _ = room
            boost_ended = room_update["boost_ended_at"] == to_iso(now)
            if not (boost_ended or (inp.fan_level or 0) > inp.max_fan_level):
                continue
            target = _target("heat", fan=target.get("fan_mode"))
            calls = build_calls(entity, cur, target)
            if not calls:
                continue
        on_call = {"last_change": [head, to_iso(now)]}
        if kind == "off_refused" and not fresh and changing_mode:
            on_call["sensor_fallback"] = [head, True]
        actions.append(
            {
                "head": head,
                "entity_id": entity,
                "kind": kind,
                "reason": reason,
                "target": target,
                "calls": calls,
                "on_call": on_call,
                "on_verify": on_verify,
            }
        )
        if room_update is not None and kind == "regulator":
            act = actions[-1]
            act["room_update"] = room_update
            cold_calls = {}
            if cold_reason := entry["decision"].get("cold_reason"):
                cold_calls["climate/set_temperature"] = cold_reason
            if room_update["boost_since"] == to_iso(now):
                cold_calls["climate/set_fan_mode"] = "cold_boost"
            if cold_calls:
                act["cold_calls"] = cold_calls
            services = {service for service, _ in calls}
            if (
                not selection_recovery
                and stagger_s > 0
                and services & REGULATOR_STAGGER_FIELDS.keys()
            ):
                cold = bool(services & cold_calls.keys())
                strong = (
                    "climate/set_temperature" in services
                    and entry["decision"]["reason"] == "strong_down"
                )
                priority = 0 if cold else 1 if strong else 2
                predicted = entry["predicted_c"]
                error = (
                    abs(predicted - goal["target_c"]) if predicted is not None else 0.0
                )
                regulator_priorities[head] = (priority, -error)

    winner = None
    stagger_until = _stagger_until(st, now, stagger_s)
    if regulator_priorities:
        best = min(regulator_priorities, key=regulator_priorities.__getitem__)
        cold_can_preempt = regulator_priorities[best][0] == 0 and not st.get(
            "regulator_stagger_cold"
        )
        if stagger_until is None or now >= stagger_until or cold_can_preempt:
            winner = best
    selected = []
    for action in actions:
        head = action["head"]
        if head in regulator_priorities:
            send_service = None
            if head == winner:
                cold_calls = action.get("cold_calls", {})
                candidates = [
                    service
                    for service, _ in action["calls"]
                    if service in REGULATOR_STAGGER_FIELDS
                ]
                send_service = min(
                    candidates, key=lambda service: service not in cold_calls
                )
            target = dict(action["target"])
            calls = []
            for service, data in action["calls"]:
                field = REGULATOR_STAGGER_FIELDS.get(service)
                if field is None or service == send_service:
                    calls.append((service, data))
                else:
                    target.pop(field)
            if len(calls) != len(action["calls"]):
                note(head, "rate_limited", "stagger")
                if not calls:
                    continue
                action.update(calls=calls, target=target)
        until = to_iso(now + timedelta(seconds=lim.expected_window_s))
        st["expected"][head] = {**action["target"], "until": until}
        selected.append(action)
    return selected, decisions, st


def mode_transition(
    *,
    prev: str | None,
    mode: str | None,
    state: dict,
    heads: dict,
    snapshot_states: dict,
    scene_exists: bool,
    scene_id: str,
    now: datetime,
    lim: Limits,
) -> tuple[list, list, dict]:
    """Takeover snapshot / restore. Returns (actions, decisions, state).

    snapshot_states: entity -> {"hvac_mode", "temperature", "fan_mode"} read now
    (persisted, because scene.create snapshots are lost on HA restart).

    - Entering 'versuch': take a snapshot unless one from THIS takeover exists.
      A snapshot that already went through a hand-back ('aus') is a leftover:
      it is kept as previous_snapshot and replaced by a fresh one.
    - In 'aus' with a snapshot: restore, one at a time (pending read-back
      blocks re-issue), at least RESTORE_RETRY_MIN apart. Only read-backs that
      ran and failed count; after MAX_RESTORE_ATTEMPTS the snapshot is marked
      restore_failed and kept (never deleted unconfirmed).
    - Any mode change resets emergency episodes. Pauses are never touched.
    """
    st = copy.deepcopy(state)
    actions: list = []
    decisions: list = []
    if mode not in MODES:
        return actions, decisions, st
    if mode != prev:
        st["emergency"] = {}
        st["sensor_fallback"].clear()
    entities = [heads[h]["climate"] for h in sorted(heads)]
    if mode == "versuch" and prev != "versuch":
        old = st.get("snapshot")
        if old and old.get("handback"):
            st["previous_snapshot"] = old
            st["snapshot"] = None
            decisions.append(
                {
                    "kind": "snapshot_replaced",
                    "reason": f"leftover snapshot from {old.get('created_at')} "
                    "(hand-back unconfirmed) discarded; kept as previous_snapshot",
                }
            )
        st["pending"].pop("restore", None)
        st["restore_attempts"], st["restore_at"] = 0, None
        if not st.get("snapshot"):
            st["snapshot"] = {"created_at": to_iso(now), "states": snapshot_states}
            actions.append(
                {
                    "kind": "snapshot",
                    "reason": f"takeover ({prev} -> versuch)",
                    "calls": [
                        (
                            "scene/create",
                            {"scene_id": scene_id, "snapshot_entities": entities},
                        )
                    ],
                }
            )
    elif mode == "aus" and st.get("snapshot"):
        snap = st["snapshot"]
        snap["handback"] = True
        last = parse_ts(st.get("restore_at"))
        if snap.get("restore_failed") or "restore" in st["pending"]:
            pass
        elif last is None or now - last >= timedelta(minutes=RESTORE_RETRY_MIN):
            saved = snap.get("states") or {}
            if scene_exists:
                call = ("scene/turn_on", {"entity_id": f"scene.{scene_id}"})
            else:  # scene lost (HA restart) -> apply persisted copy
                ents = {}
                for ent, s in saved.items():
                    e = {"state": s["hvac_mode"]}
                    for k in ("temperature", "fan_mode"):
                        if s.get(k) is not None:
                            e[k] = s[k]
                    ents[ent] = e
                call = ("scene/apply", {"entities": ents})
            until = to_iso(now + timedelta(seconds=lim.expected_window_s))
            head_of = {heads[h]["climate"]: h for h in heads}
            for ent, s in saved.items():
                if ent in head_of:
                    st["expected"][head_of[ent]] = {**s, "until": until}
            st["restore_at"] = to_iso(now)
            actions.append(
                {
                    "kind": "restore",
                    "reason": f"hand back ({prev} -> aus), "
                    f"{st['restore_attempts']} unconfirmed so far",
                    "calls": [call],
                    "checks": saved,
                    "on_verify": {"restore_done": True},
                    "on_fail": {"restore_unconfirmed": True},
                }
            )
    st["last_mode"] = mode
    return actions, decisions, st


def track_return_air(state: dict, head: str, value, now: datetime) -> dict:
    """Remember when a head's current_temperature last CHANGED.

    The first observation has no known change time (ts None -> stale), so a
    frozen return-air reading can never look fresh.
    """
    if not _is_number(value):
        return state
    rec = state["return_air"].get(head)
    if rec is None:
        state["return_air"][head] = {"value": value, "ts": None}
    elif not _temp_eq(rec.get("value"), value):
        state["return_air"][head] = {"value": value, "ts": to_iso(now)}
    return state


def return_air_view(state: dict, head: str, now: datetime) -> dict:
    rec = state["return_air"].get(head) or {}
    ts = parse_ts(rec.get("ts"))
    if ts is None or not _is_number(rec.get("value")):
        return {"value": rec.get("value"), "age_min": None}
    return {"value": rec["value"], "age_min": minutes_since(ts, now)}


def _field_values(s: dict | None) -> dict | None:
    if not isinstance(s, dict) or s.get("state") in BAD_STATES:
        return None
    attrs = s.get("attributes") or {}
    return {
        "hvac_mode": s.get("state"),
        "temperature": attrs.get("temperature"),
        "fan_mode": attrs.get("fan_mode"),
    }


def classify_change(
    head: str,
    old: dict | None,
    new: dict | None,
    state: dict,
    now: datetime,
    lim: Limits,
) -> tuple[bool, str | None, dict]:
    """Handle a manual override or resumption from a climate state change.

    Returns (handled, reason, new_state). Own changes are recognised by the
    AppDaemon user id in the context or by matching pending expected values.
    A rounded regulator readback returns a journal kind with handled=False.
    """
    st = copy.deepcopy(state)
    expire(st, now)
    o, n = _field_values(old), _field_values(new)
    if o is None or n is None:
        return False, None, st  # (un)availability transitions are not overrides
    changed = {}
    for f in ("hvac_mode", "temperature", "fan_mode"):
        if f != "hvac_mode" and (n["hvac_mode"] == "off" or o[f] is None):
            continue  # attributes vanish/reappear with off/on; not a decision
        same = _temp_eq(o[f], n[f]) if f == "temperature" else o[f] == n[f]
        if not same:
            changed[f] = n[f]
    if not changed:
        return False, None, st
    user = ((new or {}).get("context") or {}).get("user_id")
    if st.get("ad_user_id") and user == st["ad_user_id"]:
        return False, None, st
    exp = st["expected"].get(head)
    commanded = st["regulator_setpoints"].get(head, st["regulator_readback"].get(head))
    # HA may show the command until the delayed KNX readback corrects it.
    rounded = (
        user is None
        and _rounded_setpoint_matches(commanded, changed.get("temperature"))
        and (
            _temp_eq(commanded, o["temperature"])
            or _temp_eq(commanded, (exp or {}).get("temperature"))
        )
    )
    if rounded:
        del changed["temperature"]
        st["regulator_setpoints"][head] = commanded
        st["regulator_readback"].pop(head, None)
    if (
        not changed
        or exp
        and all(
            f in exp and (_temp_eq(exp[f], v) if f == "temperature" else exp[f] == v)
            for f, v in changed.items()
        )
    ):
        return False, "regulator_readback_mismatch" if rounded else None, st
    st["expected"].pop(head, None)
    st["sensor_fallback"].pop(head, None)
    if "temperature" in changed:
        st["regulator_setpoints"].pop(head, None)
        st["regulator_readback"].pop(head, None)
        if head in st["room_regulator"]:
            st["room_regulator"][head]["last_step_at"] = to_iso(now)
    if (
        head in st["paused"]
        and o["hvac_mode"] == "off"
        and changed.get("hvac_mode") == "heat"
    ):
        del st["paused"][head]
        st["last_mode_change"][head] = to_iso(now)
        return True, "manual off -> heat; released override pause", st
    until = now + timedelta(hours=lim.override_pause_hours)
    versions = st.setdefault("pause_versions", {})
    previous = max(
        (
            ts
            for ts in (parse_ts(versions.get(head)), parse_ts(st["paused"].get(head)))
            if ts is not None
        ),
        default=None,
    )
    if previous is not None and until <= previous:
        until = previous + timedelta(microseconds=1)
    versions[head] = to_iso(until)
    st["paused"][head] = to_iso(until)
    reason = (
        f"manual change {changed} by user_id={user!r}; paused until {to_iso(until)}"
    )
    return True, reason, st


def extract_user_id(result) -> str | None:
    """Find context.user_id in a call_service result (shape varies by version)."""
    stack = [result]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            ctx = item.get("context")
            if isinstance(ctx, dict) and isinstance(ctx.get("user_id"), str):
                return ctx["user_id"]
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return None


def climate_view(s: dict | None) -> dict | None:
    """Reduce a full HA state dict to what decide() needs."""
    v = _field_values(s)
    if v is None:
        return None
    t = v["temperature"]
    try:
        v["temperature"] = None if t is None else float(t)
    except (TypeError, ValueError):
        v["temperature"] = None
    return v


def newest_state_timestamp(s: dict) -> datetime | None:
    return max(
        (
            stamp
            for key in ("last_reported", "last_updated", "last_changed")
            if (stamp := parse_ts(s.get(key))) is not None
        ),
        default=None,
    )


def state_age_min(s: dict, now: datetime) -> float | None:
    return minutes_since(newest_state_timestamp(s), now)


def sensor_view(s: dict | None, now: datetime) -> dict:
    """{"value", "age_min"} from a room-sensor state (heads with a sensor).

    Heads without room sensor use track_return_air/return_air_view instead,
    because the climate entity's timestamps move on setpoint changes too.
    """
    if not isinstance(s, dict) or s.get("state") in BAD_STATES:
        return {"value": None, "age_min": None}
    try:
        value = float(s.get("state"))
    except (TypeError, ValueError):
        return {"value": None, "age_min": None}
    if not math.isfinite(value):
        return {"value": None, "age_min": None}
    return {"value": value, "age_min": state_age_min(s, now)}


# --------------------------------------------------------------------------
# AppDaemon adapter
# --------------------------------------------------------------------------


# Bumped by every initialize(). AppDaemon 4.5 may call initialize() again after
# an HA reconnect without stopping the app; callbacks registered by an older
# call must then retire, or two cycles actuate the same units.
_GENERATION = {}
_INSTANCE_LOCKS = {}
_GENERATION_LOCK = threading.Lock()


class AcOptimizerExecutor(hass.Hass):
    """Thin I/O shell around the pure core above."""

    def initialize(self):
        a = self.args
        self.status_entity = a.get("status_entity", "sensor.ac_optimizer_status")
        with _GENERATION_LOCK:
            self._lock = _INSTANCE_LOCKS.setdefault(
                self.status_entity, threading.RLock()
            )
        with self._lock:
            self._gen = _GENERATION.get(self.status_entity, 0) + 1
            _GENERATION[self.status_entity] = self._gen
        self.plan_url = a.get("plan_url")
        key = a.get("plan_hmac_key") or ""
        try:
            self.plan_key = bytes.fromhex(str(key).strip())
        except ValueError:
            self.plan_key = b""
        self.mode_entity = a.get("mode_entity", "input_select.ac_optimizer_modus")
        self.maintenance_enabled = a.get("maintenance_enabled") is True
        self.maintenance_entity = a.get("maintenance_entity", MAINTENANCE_ENTITY)
        self.state_file = a.get(
            "state_file", "/config/ac_optimizer_executor_state.json"
        )
        self.action_log = a.get("action_log", "/config/ac_optimizer_actions.jsonl")
        self.scene_id = a.get("scene_id", "ac_optimizer_takeover")
        self.interval_s = int(a.get("interval_s", 300))
        self.verify_delay_s = int(a.get("verify_delay_s", 15))
        self.fetch_timeout_s = float(a.get("fetch_timeout_s", 10))
        self.joint_only = a.get("joint_only") is True
        self.known_arms = (
            JOINT_ARMS if self.joint_only else tuple(a.get("known_arms", DEFAULT_ARMS))
        )
        self.last_error = None
        self.room_report_error = None
        self._missing_room_reports: set[str] = set()
        self.heads = self._heads_from_args(a.get("heads"))
        self.tv_head = next(
            (h for h, cfg in self.heads.items() if cfg.get("tv_head")), None
        )
        self.climatiq_units = {}
        for head, cfg in self.heads.items():
            sensor = cfg.get("comfort_sensor")
            if (
                sensor
                and sum(c.get("comfort_sensor") == sensor for c in self.heads.values())
                == 1
                and sum(c["climate"] == cfg["climate"] for c in self.heads.values())
                == 1
            ):
                self.climatiq_units[sensor] = cfg["climate"]
        self.climatiq_ack = None
        self.regulator_heads = self._regulator_heads_from_args(
            a.get("regulator_heads", [])
        )
        self.regulator_dry_run = a.get("regulator_dry_run") is not False
        self.outdoor_sensor = a.get("outdoor_sensor")
        self._room_events = {}
        self._room_samples = {}
        self._last_regulator_reason = {}
        self._regulator_eval_logged_at = {}
        self._stagger_heads: set[str] = set()
        self._stagger_handle = None
        self.lim, lim_errors = limits_from_args(a)
        self.explicit_step = (
            self.lim.setpoint_step
            if a.get("setpoint_step") in (0.5, 1.0) and not lim_errors
            else None
        )
        self.regulator_cfg, self.stagger_s, tuning_errors, tuning_warnings = (
            regulator_tuning_from_args(a.get("regulator_tuning", {}))
        )
        for warning in tuning_warnings:
            self.log(warning, level="WARNING")
        if self.regulator_heads:
            self.log(
                f"room regulator setpoint grid: {self.lim.setpoint_step:g} K",
                level="INFO",
            )
        self.head_lim, head_errors = head_limits_from_args(
            a.get("head_limits"), self.lim
        )
        lim_errors += head_errors + tuning_errors
        self.plan = None
        self.plan_error = None
        self._verify_handles = {}
        self.tv_entity = a.get("tv_fan_entity")
        self._tv_handle = None
        self._tv_pending = None
        self._tv_sequence = 0

        now = self._now()
        self._reconnect_grace_until = dict.fromkeys(
            self.heads, now + timedelta(seconds=self.lim.reconnect_grace_s)
        )
        self.state, note = load_state(self.state_file, now)
        for head, until in self.state["paused"].items():
            previous = parse_ts(self.state["pause_versions"].get(head))
            current = parse_ts(until)
            if current is not None and (previous is None or current > previous):
                self.state["pause_versions"][head] = until
        self.state["last_actions"] = [
            entry
            for entry in self.state["last_actions"]
            if isinstance(entry, dict) and entry.get("kind") != "regulator"
        ]
        self._load_room_states()
        for head, target in list(self.state["room_targets"].items()):
            try:
                _check_room_target(head, target, self.heads.get(head))
            except PlanError as exc:
                self._error(f"discarding cached room target: {exc}")
                del self.state["room_targets"][head]
        self.quiet_hours = self._quiet_hours(a.get("quiet_hours", {}))
        if not self.tv_entity:
            self.state["tv_quiet"] = False
        if a.get("appdaemon_user_id"):
            self.state["ad_user_id"] = str(a["appdaemon_user_id"])
        for msg in lim_errors + ([note] if note else []):
            self._error(msg)
        if not self.plan_url:
            self._error("plan_url not configured; plans will never be valid")
        if len(self.plan_key) < 32:
            self._error("plan_hmac_key missing/invalid; plans will never be valid")

        self.listen_state(self._on_mode, self.mode_entity, gen=self._gen)
        if self.maintenance_enabled:
            self.listen_state(self._on_mode, self.maintenance_entity, gen=self._gen)
        for head, cfg in self.heads.items():
            self.listen_state(
                self._on_climate,
                cfg["climate"],
                attribute="all",
                head=head,
                gen=self._gen,
            )
            if head in self.regulator_heads:
                self.listen_state(
                    self._on_room_sensor, cfg["sensor"], head=head, gen=self._gen
                )
        self._cycle_handle = self.run_every(
            self._on_timer,
            "now",
            min(self.interval_s, 300) if self.regulator_heads else self.interval_s,
            gen=self._gen,
        )
        for sensor in self.climatiq_units:
            self.listen_state(
                self._on_resume, sensor, attribute="climatiq_resume", gen=self._gen
            )
        if self.tv_entity:
            self.listen_state(self._on_tv, self.tv_entity, gen=self._gen)
            self._schedule_tv(reapply=True)
        self.log(f"initialized; heads={sorted(self.heads)} limits={self.lim}")

    # -- config -------------------------------------------------------------

    def _regulator_heads_from_args(self, raw):
        if not isinstance(raw, list) or any(
            not isinstance(head, str) or head not in self.heads for head in raw
        ):
            self._error("regulator_heads must be a list of configured head names")
            return set()
        selected = set()
        for head in set(raw):
            sensor = self.heads[head].get("sensor")
            if isinstance(sensor, str) and sensor.strip():
                selected.add(head)
            else:
                self._error(f"regulator head {head} requires a room sensor")
        return selected

    def _quiet_hours(self, raw):
        if isinstance(raw, dict):
            start, end, cap = (
                raw.get(key, default)
                for key, default in zip(("start", "end", "max_fan"), DEFAULT_QUIET)
            )
            if (
                all(type(hour) is int and 0 <= hour < 24 for hour in (start, end))
                and cap in FAN_LEVELS
            ):
                return start, end, cap
        self._error("invalid quiet_hours, using defaults")
        return DEFAULT_QUIET

    def _load_room_states(self):
        for head, raw in self.state["room_regulator"].items():
            try:
                rs = RoomState.from_json(
                    raw,
                    warn=lambda msg: self.log(f"head {head}: {msg}", level="WARNING"),
                )
                if (
                    raw.keys()
                    - rs.to_json().keys()
                    - {
                        "hold",
                        "last_learn_at",
                        "last_cold_temp_c",
                        "pending_cold_setpoint_c",
                    }
                    or any(
                        value is not None and not _is_number(value)
                        for value in (
                            rs.cold_base_setpoint_c,
                            rs.cold_base_floor_c,
                            rs.cold_base_target_c,
                            rs.cold_base_bucket_c,
                            rs.last_outdoor_bucket_c,
                            rs.last_floor_c,
                        )
                    )
                    or rs.pending_direction not in (None, "up", "down")
                    or type(rs.cold_unwinding) is not bool
                    or type(rs.pending_count) is not int
                    or rs.pending_count < 0
                    or not _is_number(rs.overshoot_km)
                    or rs.overshoot_km < 0
                    or any(
                        d is not None and d.tzinfo is None
                        for d in (
                            rs.last_step_at,
                            rs.strong_at,
                            rs.boost_since,
                            rs.boost_ended_at,
                            rs.last_integrated_at,
                            rs.last_cold_at,
                            rs.floor_raised_at,
                            rs.last_floor_rise_at,
                            rs.last_overshoot_at,
                            rs.cold_above_floor_at,
                            rs.cold_flat_at,
                        )
                    )
                ):
                    raise ValueError("invalid room state fields")
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                self._error(f"head {head}: invalid RoomState ({exc}), resetting")
                rs = RoomState()
            self.state["room_regulator"][head] = rs.to_json()

    def _heads_from_args(self, raw) -> dict:
        if not isinstance(raw, dict) or not raw:
            self._error("heads must be an explicit nonempty mapping; control disabled")
            return {}
        heads = {}
        for name, cfg in raw.items():
            if not isinstance(name, str) or not name or not isinstance(cfg, dict):
                self._error(f"invalid head config {name!r}; control disabled")
                return {}
            ent = cfg.get("climate")
            if (
                not isinstance(ent, str)
                or not ent.startswith("climate.")
                or not ENTITY_ID.fullmatch(ent)
                or any(c["climate"] == ent for c in heads.values())
            ):
                self._error(
                    f"head {name}: invalid or duplicate climate {ent!r}; control disabled"
                )
                return {}
            sensor = cfg.get("sensor")
            if sensor is not None and (
                not isinstance(sensor, str) or not ENTITY_ID.fullmatch(sensor)
            ):
                self._error(f"head {name}: invalid sensor entity ID {sensor!r}")
                sensor = None
            heads[name] = {"climate": ent, "sensor": sensor}
            for flag in ("tv_head", "strong_warm_anchor", "legacy_night"):
                heads[name][flag] = cfg.get(flag) is True
            comfort = cfg.get("comfort_sensor")
            if (
                isinstance(comfort, str)
                and comfort.startswith("sensor.")
                and ENTITY_ID.fullmatch(comfort)
            ):
                heads[name]["comfort_sensor"] = comfort
        if sum(cfg["tv_head"] for cfg in heads.values()) > 1:
            self._error("multiple tv_head assignments; control disabled")
            return {}
        return heads

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _now() -> datetime:
        return datetime.now(UTC)

    def _error(self, msg: str) -> None:
        self.last_error = f"{to_iso(self._now())} {msg}"
        self.log(msg, level="ERROR")

    def _safe(self, fn, *args, _generation=None, **kwargs):
        try:
            with self._lock:
                if _generation is not None and self._retired({"gen": _generation}):
                    return None
                return fn(*args, **kwargs)
        except Exception as exc:  # never raise out of a callback
            self._error(f"{fn.__name__} failed: {exc!r}\n{traceback.format_exc()}")
            return None

    def _journal(self, entry: dict) -> None:
        now = self._now()
        kind = entry.get("kind")
        if kind in ("regulator_error", "regulator_readback_mismatch"):
            head = entry["head"]
            cooldown = self.state[f"{kind}_until"]
            if _active_until(cooldown, head, now):
                return
            cooldown[head] = to_iso(now + timedelta(hours=1))
        entry = {"ts": to_iso(now), **entry}
        if kind == "regulator" or (
            kind == "rate_limited" and entry.get("reason") == "stagger"
        ):
            level = "DEBUG"
        elif kind == "regulator_eval":
            level = "INFO"
        else:
            self.state["last_actions"] = self.state["last_actions"][-9:] + [entry]
            level = (
                "WARNING"
                if kind in ("emergency", "override", "regulator_error")
                else "INFO"
            )
        separators = (",", ":") if kind == "regulator_eval" else None
        encoded = json.dumps(entry, ensure_ascii=False, separators=separators)
        self.log(encoded, level=level)
        try:
            if (
                os.path.exists(self.action_log)
                and os.path.getsize(self.action_log) > 5e6
            ):
                os.replace(self.action_log, self.action_log + ".1")
            with open(self.action_log, "a", encoding="utf-8") as fh:
                fh.write(encoded + "\n")
        except OSError as exc:
            self._error(f"action log write failed: {exc}")

    def _persist(self) -> None:
        try:
            save_state(self.state_file, self.state)
        except OSError as exc:
            self._error(f"state save failed: {exc}")

    def _log_regulator_eval(self, entry, evaluation, now):
        head = entry["head"]
        reason = entry["decision"]["reason"]
        previous = self._last_regulator_reason.get(head, "hold")
        self._last_regulator_reason[head] = reason
        if reason == previous == "hold":
            return
        key = (head, reason)
        last = self._regulator_eval_logged_at.get(key)
        if last is not None and now - last < timedelta(minutes=15):
            return
        self._regulator_eval_logged_at[key] = now
        self._journal(
            {
                "kind": "regulator_eval",
                "head": head,
                "reason": reason,
                "setpoint": entry["decision"]["setpoint_c"],
                **{
                    name: round(value, 3) if value is not None else None
                    for name, value in evaluation.items()
                },
            }
        )

    def _read_mode(self) -> str | None:
        m = self.get_state(self.mode_entity)
        return m if m in MODES else None

    def _full_state(self, entity: str | None) -> dict | None:
        if not entity:
            return None
        s = self.get_state(entity, attribute="all")
        return s if isinstance(s, dict) else None

    def _room_reports(self) -> dict:
        """Read HA's live states via its template engine, bypassing state serialization."""
        entities = {cfg["sensor"] for cfg in self.heads.values() if cfg["sensor"]}
        if not entities:
            return {}
        # HA Core #181392 also affects GET /api/states for unchanged readings.
        template = (
            f"{{% set entities = {json.dumps(sorted(entities))} %}}"
            + """
{%- set batch = namespace(reports=[]) -%}
{%- for entity in entities -%}
    {%- set reading = states[entity] -%}
    {%- if reading is not none -%}
        {%- set values = namespace(pairs=[('state', reading.state)]) -%}
        {%- for field in ('last_reported', 'last_updated', 'last_changed') -%}
            {%- if reading[field] is defined and reading[field] -%}
                {%- set values.pairs = values.pairs + [(field, reading[field].isoformat())] -%}
            {%- endif -%}
        {%- endfor -%}
        {%- set batch.reports = batch.reports + [(entity, dict(values.pairs))] -%}
    {%- endif -%}
{%- endfor -%}
{{ dict(batch.reports) | to_json }}
"""
        )
        detail = ""
        try:
            reports = self.render_template(template, timeout=5)
            if isinstance(reports, str):
                reports = json.loads(reports)
            if not isinstance(reports, dict):
                detail = f" ({type(reports).__name__} returned)"
                reports = {}
        except Exception as exc:
            detail = f" ({type(exc).__name__})"
            reports = {}
        available = {
            entity: report
            for entity in entities
            if isinstance(report := reports.get(entity), dict) and "state" in report
        }
        missing = entities - available.keys()
        self.room_report_error = (
            f"live room reports missing: {', '.join(sorted(missing))}{detail}"
            if missing
            else None
        )
        if newly_missing := missing - self._missing_room_reports:
            self.log(
                f"live room reports missing: {', '.join(sorted(newly_missing))}{detail}",
                level="WARNING",
            )
        if recovered := self._missing_room_reports - missing:
            self.log(f"live room reports recovered: {', '.join(sorted(recovered))}")
        self._missing_room_reports = missing
        return available

    def _room_sensor(self, entity: str, now: datetime, report: dict | None) -> dict:
        """Age the last valid room reading by its report, even during HA outages."""
        if not isinstance(report, dict):
            try:
                report = self._full_state(entity)
            except Exception:
                # The missing live report is already logged once for this sensor.
                report = None
        value = sensor_view(report, now)["value"]
        reported = newest_state_timestamp(report or {})
        reports = self.state["room_sensor_reports"]
        cached = reports.get(entity) or {}
        previous = parse_ts(cached.get("last_reported"))
        sampled_at = self._now()
        if (
            value is not None
            and reported is not None
            and reported <= sampled_at
            and (previous is None or previous <= reported)
        ):
            reports[entity] = cached = {
                "value": value,
                "last_reported": to_iso(reported),
            }
            previous = reported
        age = minutes_since(previous, now)
        if previous is not None and now < previous <= sampled_at:
            age = 0.0  # a report may arrive while the current cycle reads HA
        return {"value": cached.get("value"), "age_min": age, "reported_age_min": age}

    def _maintenance_state(self) -> dict:
        if self.maintenance_enabled:
            return self._full_state(self.maintenance_entity) or {}
        return {"state": "off"}

    def _maintenance_paused(self, since: datetime | None = None) -> bool:
        state = self._maintenance_state()
        if state.get("state") != "off":
            return True
        # A climate event or verification queued before the switch went off
        # must not create a pause or exclusion after maintenance.
        changed = parse_ts(state.get("last_changed"))
        return since is not None and changed is not None and since < changed

    # -- plan ---------------------------------------------------------------

    def _fetch_raw(self) -> bytes:
        req = urllib.request.Request(self.plan_url, method="GET")
        with urllib.request.urlopen(req, timeout=self.fetch_timeout_s) as resp:
            if resp.status != 200:
                raise PlanError(f"HTTP {resp.status}")
            return resp.read(MAX_PLAN_BYTES + 1)

    def _refresh_plan(self, now: datetime) -> None:
        try:
            if not self.plan_url:
                raise OSError("plan_url not configured")
            raw = self._fetch_raw()
        except Exception as exc:  # transport: keep a still-valid cached plan
            self.plan_error = f"fetch failed: {type(exc).__name__}: {exc}"
            self.log(self.plan_error, level="WARNING")
            return
        try:
            plan = validate_plan(
                raw,
                self.plan_key,
                now,
                self.lim,
                self.heads,
                self.known_arms,
                parse_ts(self.state.get("last_plan_generated_at")),
            )
        except PlanError as exc:
            # a rejected plan invalidates the cache immediately; the stale
            # timer keeps counting from the last valid plan
            self.plan = None
            self.plan_error = f"rejected: {exc}"
            self.log(f"plan {self.plan_error}", level="WARNING")
            return
        self.plan, self.plan_error = plan, None
        self.state["last_valid_plan_at"] = to_iso(now)
        self.state["last_plan_generated_at"] = plan["generated_at"]
        self.state["plan_mode"] = plan["mode"]
        self.state["baseline_done"] = []
        if not plan.get("ems_lease"):
            self.state["room_targets"] = {
                head: {
                    key: value
                    for key, value in ph.items()
                    if key
                    in ROOM_TARGET_FIELDS
                    | {"hvac_mode", "in_set", "quiet", "recovery_floor_c"}
                }
                for head, ph in plan["heads"].items()
                if "target_c" in ph
            }

    def _current_plan(self, now: datetime) -> dict | None:
        if self.plan is None:
            return None
        until = parse_ts(self.plan["valid_until"])
        return self.plan if until is not None and until > now else None

    # -- callbacks ----------------------------------------------------------

    def _resume_ready(self, head, now, *, paused=True):
        plan = self._current_plan(now)
        last = parse_ts(self.state.get("last_valid_plan_at"))
        return bool(
            head in self.heads
            and self.heads[head].get("comfort_sensor") in self.climatiq_units
            and self.get_state(self.mode_entity) == "versuch"
            and not self._maintenance_paused()
            and plan is not None
            and plan["mode"] == "experiment"
            and head in plan["heads"]
            and (not self.joint_only or plan["block"]["arm"] in JOINT_ARMS)
            and last is not None
            and 0 <= minutes_since(last, now) < self.lim.stale_plan_min
            and bool(_active_until(self.state["paused"], head, now)) == paused
            and not _active_until(self.state["excluded"], head, now)
            and "restore" not in self.state["pending"]
            and f"head:{head}" not in self.state["pending"]
            and head not in self.state["emergency"]
            and not (head in self.regulator_heads and self.regulator_dry_run)
        )

    def _on_resume(self, entity, attribute, old, new, **kwargs):
        self._safe(self._handle_resume, entity, attribute, new, kwargs)

    def _handle_resume(self, entity, attribute, request, kwargs):
        # Generation is checked inside the same lock as validation and persistence.
        if self._retired(kwargs):
            return
        if not isinstance(request, dict):
            return
        request_id = request.get("id")
        if not isinstance(request_id, str) or not re.fullmatch(
            r"[0-9a-f]{32}", request_id
        ):
            return
        now = self._now()
        accepted = False
        head = next(
            (h for h, c in self.heads.items() if c.get("comfort_sensor") == entity),
            None,
        )
        expires = parse_ts(request.get("expires"))
        try:
            utc_expiry = datetime.fromisoformat(
                request["expires"].replace("Z", "+00:00")
            ).utcoffset() == timedelta(0)
        except (KeyError, AttributeError, TypeError, ValueError):
            utc_expiry = False
        if (
            attribute == "climatiq_resume"
            and entity in self.climatiq_units
            and self.get_state(entity, attribute="climatiq_resume") == request
            and request.get("climate") == self.climatiq_units[entity]
            and request.get("status") == self.status_entity
            and expires is not None
            and utc_expiry
            and now < expires <= now + timedelta(seconds=10)
            and self._resume_ready(head, now)
            and request.get("until") == self.state["paused"].get(head)
        ):
            until = self.state["paused"].pop(head)
            try:
                # _persist deliberately swallows errors; this transaction must not.
                save_state(self.state_file, self.state)
            except Exception as exc:
                self.state["paused"][head] = until
                self._error(f"resume state save failed: {exc}")
            else:
                accepted = True
        self.climatiq_ack = {"id": request_id, "accepted": accepted}
        self._publish(self.get_state(self.mode_entity), now)

    def _retired(self, kwargs) -> bool:
        return kwargs.get("gen") != self._gen or self._gen != _GENERATION.get(
            self.status_entity
        )

    def _on_timer(self, **kwargs):
        if not self._retired(kwargs):
            self._safe(self._cycle, fetch=True, _generation=kwargs["gen"])

    def _on_mode(self, entity, attribute, old, new, **kwargs):
        if not self._retired(kwargs):
            self._safe(self._cycle, fetch=False, _generation=kwargs["gen"])

    def _on_room_sensor(self, entity, attribute, old, new, **kwargs):
        if not self.regulator_dry_run and not self._retired(kwargs):
            self._safe(
                self._cycle,
                fetch=False,
                event_head=kwargs["head"],
                _generation=kwargs["gen"],
            )

    def _on_stagger_retry(self, **kwargs):
        if not self._retired(kwargs):
            self._safe(self._retry_stagger, _generation=kwargs["gen"])

    def _on_climate(self, entity, attribute, old, new, **kwargs):
        if not self._retired(kwargs):
            self._safe(
                self._handle_climate_change,
                kwargs.get("head"),
                old,
                new,
                _generation=kwargs["gen"],
            )

    def _on_tv(self, entity, attribute, old, new, **kwargs):
        if not self._retired(kwargs):
            self._safe(self._schedule_tv, _generation=kwargs["gen"])

    def _on_tv_settled(self, **kwargs):
        if not self._retired(kwargs):
            self._safe(self._settle_tv, kwargs["sequence"], _generation=kwargs["gen"])

    def _on_verify(self, **kwargs):
        if self._retired(kwargs):
            return
        self._safe(
            self._verify,
            kwargs.get("key"),
            kwargs.get("checks") or {},
            kwargs.get("commit") or {},
            kwargs.get("issued_at"),
            _generation=kwargs["gen"],
        )

    # -- core glue ----------------------------------------------------------

    def _track_return_air(self, head: str, s: dict | None, now: datetime) -> None:
        if head in self.heads and not self.heads[head].get("sensor"):
            if isinstance(s, dict) and s.get("state") not in BAD_STATES:
                value = (s.get("attributes") or {}).get("current_temperature")
                self.state = track_return_air(self.state, head, value, now)

    def _tv_is_on(self) -> bool:
        return self.get_state(self.tv_entity) in TV_ACTIVE_STATES

    def _schedule_tv(self, reapply: bool = False) -> None:
        if not self.tv_entity:
            return
        active = self._tv_is_on()
        if active == self._tv_pending:
            return
        if self._tv_handle is not None:
            self.cancel_timer(self._tv_handle)
            self._tv_handle = None
        self._tv_sequence += 1
        self._tv_pending = None
        if active != self.state["tv_quiet"] or (active and reapply):
            self._tv_pending = active
            self._tv_handle = self.run_in(
                self._on_tv_settled,
                3 if active else 30,
                gen=self._gen,
                sequence=self._tv_sequence,
            )

    def _settle_tv(self, sequence: int) -> None:
        if sequence != self._tv_sequence or self._tv_pending is None:
            return
        active = self._tv_pending
        self._tv_handle = self._tv_pending = None
        if active != self._tv_is_on():
            self._schedule_tv()
            return
        changed = active != self.state["tv_quiet"]
        self.state["tv_quiet"] = active
        now, mode = self._now(), self._read_mode()
        if active and mode == "versuch" and self._current_plan(now) is None:
            self._refresh_plan(now)
        plan = self._current_plan(now)
        if changed:
            self._journal(
                {
                    "kind": "tv_fan_limit_state",
                    "head": self.tv_head,
                    "active": active,
                    "limit": TV_FAN_LIMIT if active else None,
                    "block": plan["block"]["id"] if plan else None,
                }
            )
        self._enforce_tv_fan_limit(now, mode)
        self._finish_cycle(mode, now)

    def _enforce_tv_fan_limit(self, now: datetime, mode: str | None) -> None:
        """Reduce only the fan of an already heating head, even during a pause."""
        plan = self._current_plan(now)
        if (
            self._maintenance_paused(now)
            or not self.state["tv_quiet"]
            or plan is None
            or not actuation_allowed(mode, plan, self.state)
            or self.tv_head not in self.heads
            or self.tv_head in self._verify_handles
            or "tv_fan_limit" in self._verify_handles
        ):
            return
        entity = self.heads[self.tv_head]["climate"]
        current = climate_view(self._full_state(entity))
        if current is None or current["hvac_mode"] != "heat":
            return
        old_fan = current["fan_mode"]
        fan = tv_fan(old_fan)
        if fan == old_fan:
            return
        expected = self.state["expected"].get(self.tv_head, {})
        if (parse_ts(expected.get("until")) or now) <= now:
            expected = {}
        self.state["expected"][self.tv_head] = {
            **expected,
            "fan_mode": fan,
            "until": to_iso(now + timedelta(seconds=self.lim.expected_window_s)),
        }
        self._execute(
            {
                "kind": "tv_fan_limit",
                "head": self.tv_head,
                "entity_id": entity,
                "reason": f"TV fan limit {old_fan} -> {fan}",
                "block": plan["block"]["id"],
                "target": {"hvac_mode": "heat", "fan_mode": fan},
                "calls": [
                    ("climate/set_fan_mode", {"entity_id": entity, "fan_mode": fan})
                ],
            },
            mode,
            now,
        )

    def _room_input(self, head, now, cur, attrs, sensor, outdoor, quiet_fan, tv_quiet):
        fans = tuple(
            mode for mode in FAN_LEVELS if mode in (attrs.get("fan_modes") or ())
        )
        cap = TV_FAN_LIMIT if tv_quiet and head == self.tv_head else quiet_fan or "100%"
        max_level = sum(FAN_LEVELS.index(fan) <= FAN_LEVELS.index(cap) for fan in fans)
        current_fan = tv_fan("auto") if cur["fan_mode"] == "auto" else cur["fan_mode"]
        age, value = sensor["age_min"], sensor["value"]
        samples = self._room_samples.setdefault(head, [])
        blocked = head in self.state["paused"] or head in self.state["excluded"]
        fresh = (
            value is not None
            and age is not None
            and 0 <= age <= self.lim.sensor_max_age_min
        )
        if blocked or not fresh:
            samples.clear()
        if fresh and not blocked:
            stamp = now - timedelta(minutes=age)
            if not samples or stamp > samples[-1][0]:
                samples.append((stamp, value))
            cutoff = samples[-1][0] - timedelta(
                minutes=max(
                    COLD_TREND_WINDOW_MIN,
                    SETTLED_TREND_MIN,
                    self.regulator_cfg.trend_window_min,
                    self.regulator_cfg.strong_trend_window_min,
                    self.regulator_cfg.strong_persist_min,
                    self.regulator_cfg.observation_window_s / 60,
                )
            )
            while len(samples) > 1 and samples[1][0] <= cutoff:
                del samples[0]
        low, high = device_range(attrs, self.lim, self.explicit_step)
        last_mode = parse_ts(self.state["last_mode_change"].get(head))
        temp = cur["temperature"]
        return RoomInput(
            now=now,
            temps=tuple(samples),
            outdoor_c=outdoor,
            setpoint_c=temp if _is_number(temp) else None,
            heating=cur["hvac_mode"] == "heat",
            fan_level=fans.index(current_fan) + 1 if current_fan in fans else None,
            clamp=(low, high),
            fan_levels=len(fans),
            max_fan_level=max_level,
            learning_allowed=not (blocked or self.regulator_dry_run),
            sensor_id=self.heads[head].get("sensor"),
            damp_until=last_mode + timedelta(minutes=10)
            if last_mode and head == self.tv_head
            else None,
        ), fans

    def _transition(self, mode, now):
        snap = {
            cfg["climate"]: v
            for cfg in self.heads.values()
            if (v := climate_view(self._full_state(cfg["climate"]))) is not None
        }
        trans, tdec, state = mode_transition(
            prev=self.state.get("last_mode"),
            mode=mode,
            state=self.state,
            heads=self.heads,
            snapshot_states=snap,
            scene_exists=False,
            scene_id=self.scene_id,
            now=now,
            lim=self.lim,
        )
        if self._maintenance_paused(now):
            return False
        self.state = state
        for d in tdec:
            self._journal({"mode": mode, **d})
            self._error(d["reason"])
        for act in trans:
            self._execute(act, mode, now)
        return True

    def _schedule_stagger_retry(self) -> None:
        if self._stagger_heads and self._stagger_handle is None:
            now = self._now()
            until = _stagger_until(self.state, now, self.stagger_s)
            delay = max(1, math.ceil(((until or now) - now).total_seconds()))
            self._stagger_handle = self.run_in(
                self._on_stagger_retry, delay, gen=self._gen
            )

    def _retry_stagger(self) -> None:
        self._stagger_handle = None
        if self._stagger_heads:
            now = self._now()
            until = _stagger_until(self.state, now, self.stagger_s)
            if until is not None and until > now:
                self._schedule_stagger_retry()  # A newer call moved the end of the window.
                return
            heads, self._stagger_heads = self._stagger_heads, set()
            self._cycle(fetch=False, selected_heads=heads)

    def _cycle(
        self,
        fetch: bool,
        event_head: str | None = None,
        selected_heads: set[str] | None = None,
    ) -> None:
        now = self._now()
        if not self.heads:
            self._publish(self._read_mode(), now)
            return
        if event_head is not None:
            selected_heads = {event_head}
        full_cycle = selected_heads is None
        if full_cycle:
            self._schedule_tv()
        if fetch:
            self._refresh_plan(now)
        plan = self._current_plan(now)
        mode = self._read_mode()
        if not full_cycle and self.state.get("last_mode") != mode:
            return
        if event_head is not None:
            targets = self.state["room_targets"] if plan is None else plan["heads"]
            if "target_c" not in targets.get(event_head, {}):
                return
            last_event = self._room_events.get(event_head)
            if last_event is not None and now - last_event < timedelta(minutes=1):
                return
            self._room_events[event_head] = now
        if self._maintenance_paused(now):
            self._finish_cycle(mode, now)
            return
        if mode is None:
            self.log(
                f"{self.mode_entity} unavailable/invalid -> no actuation",
                level="WARNING",
            )
        if full_cycle and not self._transition(mode, now):
            self._finish_cycle(mode, now)
            return
        expire(self.state, now)
        climate, sensors, rooms = {}, {}, {}
        start, end, cap = self.quiet_hours
        hour = now.astimezone(LOCAL_TZ).hour
        quiet_fan = cap if (hour - start) % 24 < (end - start) % 24 else None
        outdoor_sensor = sensor_view(self._full_state(self.outdoor_sensor), now)
        outdoor_age = outdoor_sensor["age_min"]
        outdoor = (
            outdoor_sensor["value"]
            if outdoor_age is not None
            and 0 <= outdoor_age <= self.lim.sensor_max_age_min
            else None
        )
        tv_quiet = self.state["tv_quiet"]
        room_tv = tv_quiet or bool(self.tv_entity and self._tv_is_on())
        room_reports = self._room_reports()
        for head, cfg in self.heads.items():
            cs = self._full_state(cfg["climate"])
            climate[head] = climate_view(cs)
            if cfg.get("sensor"):
                entity = cfg["sensor"]
                sensors[head] = self._room_sensor(entity, now, room_reports.get(entity))
            else:
                self._track_return_air(head, cs, now)
                sensors[head] = return_air_view(self.state, head, now)
            if (
                head in self.regulator_heads
                and climate[head] is not None
                and (selected_heads is None or head in selected_heads)
                and (fetch or not self.regulator_dry_run)
            ):
                try:
                    rooms[head] = self._room_input(
                        head,
                        now,
                        climate[head],
                        cs.get("attributes") or {},
                        sensors[head],
                        outdoor,
                        quiet_fan,
                        room_tv,
                    )
                except Exception as exc:
                    self._room_samples.pop(head, None)
                    self._journal({"mode": mode, **regulator_error(head, exc)})
        actions, decisions, state = decide(
            mode=mode,
            plan=plan,
            heads=self.heads,
            climate=climate,
            sensors=sensors,
            now=now,
            state=self.state,
            lim=self.lim,
            head_lim=self.head_lim,
            tv_quiet=tv_quiet,
            joint_only=self.joint_only,
            rooms=rooms,
            dry_run=self.regulator_dry_run,
            selected_heads=selected_heads,
            verify_delay_s=self.verify_delay_s,
            regulator_cfg=self.regulator_cfg,
            stagger_s=self.stagger_s,
        )
        if self._maintenance_paused(now):
            self._finish_cycle(mode, now)
            return
        self.state = state
        for head in rooms:
            if head in state["emergency"] or head in state["excluded"]:
                self._room_samples.pop(head, None)
        for d in decisions:
            if d["kind"] == "regulator":
                self._log_regulator_eval(d, d.pop("evaluation", {}), now)
            self._journal({"mode": mode, **d})
        for act in actions:
            self._execute(act, mode, now)
        self._stagger_heads.difference_update(
            self.heads if full_cycle else selected_heads
        )
        self._stagger_heads.update(
            d["head"]
            for d in decisions
            if d["kind"] == "rate_limited" and d["reason"] == "stagger"
        )
        self._schedule_stagger_retry()
        if full_cycle:
            self._enforce_tv_fan_limit(now, mode)
        self._finish_cycle(mode, now)

    def _finish_cycle(self, mode: str | None, now: datetime) -> None:
        if self._maintenance_paused(now):
            self._room_samples.clear()
            self.state["high_since"].clear()
            self.state["emergency"].clear()
        maintenance = self._maintenance_state().get("state")
        if maintenance != "off":
            mode = "wartung" if maintenance == "on" else "wartung_unbekannt"
        self._persist()
        self._publish(mode, now)

    def _check_devices(self, calls):
        managed = {cfg["climate"] for cfg in self.heads.values()}
        for service, data in calls:
            if service == "scene/create":
                continue
            if service == "scene/apply":
                targets = data["entities"]
            elif service.startswith("climate/"):
                targets = {data["entity_id"]: data}
            else:
                raise ValueError(f"Unknown action {service}")
            for entity, target in targets.items():
                if entity not in managed:
                    raise ValueError(f"Device no longer configured: {entity}")
                if "temperature" not in target and target.get("hvac_mode") != "heat":
                    continue
                device = self._full_state(entity)
                if not device or device.get("state") in BAD_STATES:
                    raise ValueError(f"Device unavailable: {entity}")
                low, high = device_range(
                    device.get("attributes") or {}, self.lim, self.explicit_step
                )
                if "temperature" in target:
                    value = target["temperature"]
                    if (
                        not _is_number(value)
                        or not low <= value <= high
                        or not _on_grid(value, self.lim)
                    ):
                        raise ValueError(
                            f"Unsupported setpoint for {entity}: {value!r}"
                        )

    def _execute(self, act: dict, mode: str | None, cycle_started: datetime) -> bool:
        if self._maintenance_paused(cycle_started):
            return False
        try:
            self._check_devices(act["calls"])
        except ValueError as exc:
            self._error(f"Action blocked before dispatch: {exc}")
            return False
        room_update = act.get("room_update")
        cold_calls = act.get("cold_calls", {})
        head = act.get("head")
        entry = {
            k: v
            for k, v in act.items()
            if k not in ("calls", "checks", "room_update", "cold_calls")
        }
        if room_update is not None:
            entry["kind"] = "regulator_command"
        entry["mode"] = mode or self.state.get("last_mode")
        entry["calls"] = [svc for svc, _ in act["calls"]]
        for service in entry["calls"]:
            if service in cold_calls:
                entry["cold_reason"] = cold_calls[service]
                break
        self._journal(entry)
        for service, data in act["calls"]:
            if self._maintenance_paused(cycle_started):
                return False
            if room_update is not None:
                self.state["last_change"][head] = to_iso(cycle_started)
                rs = self.state["room_regulator"][head]
                if service in REGULATOR_STAGGER_FIELDS:
                    self.state["regulator_stagger_at"] = to_iso(self._now())
                    self.state["regulator_stagger_cold"] = service in cold_calls
                if service == "climate/set_temperature":
                    rs["last_step_at"] = to_iso(self._now())
            try:
                result = self.call_service(service, **data)
            except Exception as exc:
                # Legacy actions keep their existing retry rules.
                self._error(f"{service} {data} failed: {exc!r}")
                return False
            if service == "climate/set_hvac_mode" and (
                fallback := (act.get("on_call") or {}).get("sensor_fallback")
            ):
                # Heating has already been requested even if a later service fails.
                self.state = apply_commit(self.state, {"sensor_fallback": fallback})
            if service == "climate/set_temperature":
                if room_update is None:
                    self.state["regulator_setpoints"].pop(head, None)
                    self.state["regulator_readback"].pop(head, None)
                    if head in self.state["room_regulator"]:
                        self.state["room_regulator"][head].update(
                            last_step_at=to_iso(self._now()),
                            cold_base_setpoint_c=None,
                            cold_base_floor_c=None,
                            cold_base_target_c=None,
                            cold_base_bucket_c=None,
                            cold_unwinding=False,
                            unwind_trial={},
                            cold_above_floor_at=None,
                            cold_flat_at=None,
                        )
                else:
                    self.state["regulator_setpoints"][head] = data["temperature"]
                    self.state["regulator_readback"][head] = data["temperature"]
                    if room_update["strong_at"] == to_iso(cycle_started):
                        rs["strong_at"] = rs["last_step_at"]
                    if cold_calls.get(service) == "cold_step":
                        rs["last_cold_at"] = rs["last_step_at"]
                    rs["cold_base_setpoint_c"] = room_update["cold_base_setpoint_c"]
                    rs["cold_base_floor_c"] = room_update["cold_base_floor_c"]
                    rs["cold_base_target_c"] = room_update["cold_base_target_c"]
                    rs["cold_base_bucket_c"] = room_update["cold_base_bucket_c"]
                    rs["cold_unwinding"] = room_update["cold_unwinding"]
                    rs["unwind_trial"] = room_update["unwind_trial"]
                    rs["cold_above_floor_at"] = room_update["cold_above_floor_at"]
                    rs["cold_flat_at"] = room_update["cold_flat_at"]
                    rs["overshoot_km"] = room_update["overshoot_km"]
            if room_update is not None:
                if service == "climate/set_fan_mode" or data.get("hvac_mode") == "off":
                    rs.update(
                        boost_since=room_update["boost_since"],
                        boost_ended_at=room_update["boost_ended_at"],
                    )
            if not self.state.get("ad_user_id"):
                uid = extract_user_id(result)
                if uid:
                    self.state["ad_user_id"] = uid
                    self.log(f"learned AppDaemon user_id {uid}")
        self.state = apply_commit(self.state, act.get("on_call"))
        checks = {act["entity_id"]: act["target"]} if head else act.get("checks")
        if room_update is not None:
            checks = {
                act["entity_id"]: {
                    k: v
                    for k, v in act["target"].items()
                    if k != "temperature" and v is not None
                }
            }
        if checks:
            key = act["kind"] if act["kind"] == "tv_fan_limit" else head or act["kind"]
            old = self._verify_handles.pop(key, None)
            if old is not None:
                try:
                    self.cancel_timer(old)
                except Exception:
                    pass
            self._verify_handles[key] = self.run_in(
                self._on_verify,
                self.verify_delay_s,
                key=key,
                checks=checks,
                commit=act.get("on_verify") or {},
                issued_at=cycle_started,
                gen=self._gen,
            )
        return True

    def _verify(
        self, key: str, checks: dict, commit: dict, issued_at: datetime | None
    ) -> None:
        """Read back; only a confirmed result sets exclusion/done markers."""
        self._verify_handles.pop(key, None)
        if self._maintenance_paused(issued_at):
            return
        bad = {}
        confirmed_mode = None
        for entity, target in checks.items():
            cur = climate_view(self._full_state(entity))
            if key == "tv_fan_limit" and cur and cur["hvac_mode"] != "heat":
                continue
            mode_marker = commit.get("last_mode_change")
            if mode_marker and cur and cur.get("hvac_mode") == target.get("hvac_mode"):
                confirmed_mode = {
                    "last_mode_change": [mode_marker[0], to_iso(self._now())]
                }
                commit = {k: v for k, v in commit.items() if k != "last_mode_change"}
            if not state_matches(cur, target):
                bad[entity] = {"expected": target, "got": cur}
        if self._maintenance_paused(issued_at):
            return
        if confirmed_mode:
            self.state = apply_commit(self.state, confirmed_mode)
        if bad:
            msg = f"verify {key}: mismatch {bad}; markers not set, will retry"
            self._journal({"kind": "verify_mismatch", "head": key, "reason": msg})
            self._error(msg)
        else:
            self.state = apply_commit(self.state, commit)
        self._persist()

    def _handle_climate_change(self, head, old, new) -> None:
        if head is None:
            return
        now = self._now()
        self._track_return_air(head, new, now)
        if _field_values(new) is None:
            return
        if _field_values(old) is None:
            self._reconnect_grace_until[head] = now + timedelta(
                seconds=self.lim.reconnect_grace_s
            )
            return
        event_at = parse_ts(new.get("last_updated")) if isinstance(new, dict) else None
        # HA's next event supplies the previous state, including changes made
        # during the grace period, so it remains the reference after reconnect.
        if (event_at or now) < self._reconnect_grace_until.get(head, now):
            return
        if self._read_mode() != "versuch" or self._maintenance_paused(event_at):
            return
        handled, reason, state = classify_change(
            head, old, new, self.state, now, self.lim
        )
        if self._maintenance_paused(event_at):
            return
        self.state = state
        if reason == "regulator_readback_mismatch":
            self._journal(
                {
                    "mode": "versuch",
                    **_readback_mismatch(
                        head,
                        state["regulator_setpoints"][head],
                        new["attributes"]["temperature"],
                    ),
                }
            )
            self._persist()
        if handled:
            self._room_samples.pop(head, None)
            kind = "override" if head in self.state["paused"] else "override_released"
            self._journal({"kind": kind, "head": head, "reason": reason})
            if head == self.tv_head:
                self._enforce_tv_fan_limit(now, "versuch")
            self._finish_cycle("versuch", now)

    def _publish(self, mode: str | None, now: datetime) -> None:
        plan = self._current_plan(now)
        shown = plan or self.plan
        age = minutes_since(parse_ts(shown["generated_at"]), now) if shown else None
        visible = copy.deepcopy(self.state)
        expire(visible, now)
        attrs = {
            "friendly_name": "AC-Optimizer Status",
            "plan_age_min": None if age is None else round(age, 1),
            "plan_valid": plan is not None,
            "plan_mode": shown["mode"] if shown else self.state.get("plan_mode"),
            "plan_error": self.plan_error,
            "block": shown["block"]["id"] if shown else None,
            "arm": shown["block"]["arm"] if shown else None,
            "tv_fan_limit": TV_FAN_LIMIT if self.state["tv_quiet"] else None,
            "last_valid_plan_at": self.state.get("last_valid_plan_at"),
            "paused_heads": dict(visible["paused"]),
            "excluded_heads": dict(visible["excluded"]),
            "snapshot_exists": bool(self.state.get("snapshot")),
            "last_actions": list(self.state.get("last_actions") or [])[-10:],
            "last_error": self.last_error,
            "room_report_error": self.room_report_error,
            "managed_heads": sorted(self.heads),
            "managed_climates": {
                head: cfg["climate"] for head, cfg in self.heads.items()
            },
            "climatiq_units": dict(self.climatiq_units),
            "resume_ready_heads": sorted(
                head for head in self.heads if self._resume_ready(head, now)
            ),
            "climatiq_active_heads": sorted(
                head
                for head in self.heads
                if self._resume_ready(head, now, paused=False)
            ),
            "climatiq_updated_at": to_iso(now),
            "climatiq_ack": self.climatiq_ack,
        }
        self.set_state(
            self.status_entity,
            state=mode or "unbekannt",
            attributes=attrs,
            replace=True,
        )
