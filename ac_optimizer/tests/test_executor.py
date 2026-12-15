"""Tests for the AppDaemon executor (ac_optimizer/appdaemon_app).

The module imports ``appdaemon.plugins.hass.hassapi``; a tiny fake is
injected via sys.modules so the tests run without AppDaemon.
"""

import copy
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

UTC = timezone.utc
NOW = datetime(2026, 11, 2, 18, 0, tzinfo=UTC)
KEY = bytes.fromhex("11" * 32)
MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "appdaemon_app"
    / "ac_optimizer_executor.py"
)


# --------------------------------------------------------------------------
# fake AppDaemon
# --------------------------------------------------------------------------


class FakeHass:
    def __init__(self, args=None, states=None):
        self.args = args or {}
        self.states = states or {}
        self.calls = []
        self.logs = []
        self.set_states = []
        self.listeners = []
        self.timers = []
        self.cancelled = []
        self.service_result = None
        self.fail_services = set()
        self.apply_calls = True

    def log(self, msg, level="INFO", **kwargs):
        self.logs.append((level, msg))

    def get_state(self, entity_id, attribute=None, **kwargs):
        s = self.states.get(entity_id)
        if s is None:
            return None
        if attribute == "all":
            return s
        if attribute:
            return s.get("attributes", {}).get(attribute)
        return s.get("state")

    def call_service(self, service, **data):
        self.calls.append((service, data))
        if service in self.fail_services:
            raise RuntimeError(f"{service} failed")
        s = self.states.get(data.get("entity_id"))
        if self.apply_calls and s is not None and service.startswith("climate/"):
            s = dict(s, attributes=dict(s["attributes"]))
            if service == "climate/set_hvac_mode":
                s["state"] = data["hvac_mode"]
            elif service == "climate/set_temperature":
                s["attributes"]["temperature"] = data["temperature"]
            elif service == "climate/set_fan_mode":
                s["attributes"]["fan_mode"] = data["fan_mode"]
            self.states[data["entity_id"]] = s
        return self.service_result

    def set_state(self, entity_id, **kwargs):
        self.set_states.append((entity_id, kwargs))

    def listen_state(self, cb, entity_id=None, **kwargs):
        self.listeners.append((cb, entity_id, kwargs))
        return f"ls{len(self.listeners)}"

    def run_every(self, cb, start, interval, **kwargs):
        self.timers.append(("every", cb, interval, kwargs))
        return "every"

    def run_in(self, cb, delay, **kwargs):
        self.timers.append(("in", cb, delay, kwargs))
        return f"in{len(self.timers)}"

    def render_template(self, template, **kwargs):
        return {}

    def cancel_timer(self, handle):
        self.cancelled.append(handle)


def _install_fake_appdaemon():
    names = [
        "appdaemon",
        "appdaemon.plugins",
        "appdaemon.plugins.hass",
        "appdaemon.plugins.hass.hassapi",
    ]
    mods = {}
    for n in names:
        mods[n] = sys.modules.get(n) or types.ModuleType(n)
        sys.modules[n] = mods[n]
    mods["appdaemon.plugins.hass.hassapi"].Hass = FakeHass
    mods["appdaemon"].plugins = mods["appdaemon.plugins"]
    mods["appdaemon.plugins"].hass = mods["appdaemon.plugins.hass"]
    mods["appdaemon.plugins.hass"].hassapi = mods["appdaemon.plugins.hass.hassapi"]


_install_fake_appdaemon()
sys.path.insert(0, str(MODULE_PATH.parent))
_spec = importlib.util.spec_from_file_location("ac_optimizer_executor", MODULE_PATH)
ex = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ex
_spec.loader.exec_module(ex)

LIM = ex.Limits()
HEADS = {
    "zone_c": {
        "climate": "climate.unit_a",
        "sensor": "sensor.room_a",
        "tv_head": True,
        "legacy_night": True,
        "strong_warm_anchor": True,
    },
    "zone_b": {
        "climate": "climate.unit_b",
        "sensor": "sensor.room_b",
    },
    "zone_d": {
        "climate": "climate.unit_c",
        "sensor": "sensor.room_c",
    },
    # no room sensor: use the unit's return-air current_temperature
    "zone_e": {"climate": "climate.unit_d", "sensor": None},
    "zone_a": {"climate": "climate.unit_e", "sensor": None},
}


# --------------------------------------------------------------------------
# builders
# --------------------------------------------------------------------------


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


HEAT40 = {"hvac_mode": "heat", "temperature": 22.0, "fan_mode": "40%"}
ROOM_TARGET = {
    "hvac_mode": "heat",
    "target_c": 22.0,
    "floor_c": 21.625,
    "fan_policy": "normal",
    "night": False,
}
OFF = {"hvac_mode": "off"}
FULL = {
    h: {"hvac_mode": "heat", "temperature": 22.0, "fan_mode": "auto"} for h in HEADS
}


def make_plan(now=NOW, heads=None, key=KEY, sign=True, exact_heads=False, **overrides):
    """Signed plan; ``heads`` override the complete default head set."""
    # deep copies: tests mutate plan heads, which must not leak into HEAT40/FULL
    if exact_heads:
        heads = copy.deepcopy(heads)
    else:
        heads = copy.deepcopy({**FULL, **(heads or {"zone_c": HEAT40})})
    plan = {
        "schema": 1,
        "generated_at": iso(now - timedelta(minutes=1)),
        "valid_until": iso(now + timedelta(minutes=19)),
        "planner_version": "abc123",
        "model_hashes": {"thermal": "a" * 64, "power": "b" * 64},
        "mode": "experiment",
        "block": {
            "id": "2026-11-02T18:00Z/fan_40",
            "arm": "fan_40",
            "start": "2026-11-02T18:00:00Z",
            "end": "2026-11-03T00:00:00Z",
        },
        "heads": heads,
        "reason": "test",
    }
    plan.update(overrides)
    if sign:
        plan["signature"] = ex.sign_plan(plan, key)
    return plan


def raw(plan):
    return json.dumps(plan).encode()


def validate(plan, now=NOW, **kw):
    return ex.validate_plan(raw(plan), KEY, now, LIM, HEADS, **kw)


def clim(hvac="heat", temp=22.0, fan="auto"):
    return {"hvac_mode": hvac, "temperature": temp, "fan_mode": fan}


def sensor(value=22.0, age=5.0):
    return {"value": value, "age_min": age}


def run_decide(
    plan=None,
    climate=None,
    sensors=None,
    mode="versuch",
    state=None,
    now=NOW,
    head_lim=None,
    lim=None,
    joint_only=False,
    rooms=None,
    dry_run=True,
):
    st = state or ex.default_state(NOW - timedelta(hours=10))
    if plan is not None and st.get("last_valid_plan_at") is None:
        st["last_valid_plan_at"] = ex.to_iso(now)
    return ex.decide(
        mode=mode,
        plan=plan,
        heads=HEADS,
        climate=climate or {h: clim() for h in HEADS},
        sensors=sensors or {h: sensor() for h in HEADS},
        now=now,
        state=st,
        lim=lim or LIM,
        head_lim=head_lim,
        joint_only=joint_only,
        rooms=rooms,
        dry_run=dry_run,
    )


def ha_state(state, attrs=None, user_id=None, updated=NOW):
    return {
        "state": state,
        "attributes": attrs or {},
        "last_reported": ex.to_iso(updated),
        "last_updated": ex.to_iso(updated),
        "last_changed": ex.to_iso(updated),
        "context": {"id": "c", "parent_id": None, "user_id": user_id},
    }


def climate_ha(hvac="heat", temp=22.0, fan="auto", cur=22.0, user_id=None):
    return ha_state(
        hvac,
        {
            "temperature": temp,
            "fan_mode": fan,
            "current_temperature": cur,
            "min_temp": 16.0,
            "max_temp": 30.0,
            "target_temp_step": 0.5,
        },
        user_id=user_id,
    )


# --------------------------------------------------------------------------
# plan validation
# --------------------------------------------------------------------------


class PlanValidationTest(unittest.TestCase):
    def test_valid_plan_accepted(self):
        plan = validate(make_plan())
        self.assertEqual(plan["block"]["arm"], "fan_40")

    def test_bad_signature_rejected(self):
        plan = make_plan()
        plan["signature"] = "0" * 64
        with self.assertRaisesRegex(ex.PlanError, "bad signature"):
            validate(plan)

    def test_tampered_after_signing_rejected(self):
        plan = make_plan()
        plan["heads"]["zone_c"]["temperature"] = 24.0
        with self.assertRaisesRegex(ex.PlanError, "bad signature"):
            validate(plan)

    def test_wrong_key_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "bad signature"):
            validate(make_plan(key=bytes.fromhex("22" * 32)))

    def test_missing_key_rejects_everything(self):
        with self.assertRaisesRegex(ex.PlanError, "HMAC key"):
            ex.validate_plan(raw(make_plan()), b"", NOW, LIM, HEADS)

    def test_expired_rejected(self):
        plan = make_plan(valid_until=iso(NOW - timedelta(seconds=1)))
        with self.assertRaisesRegex(ex.PlanError, "expired"):
            validate(plan)

    def test_future_generated_at_rejected(self):
        plan = make_plan(
            generated_at=iso(NOW + timedelta(minutes=3)),
            valid_until=iso(NOW + timedelta(minutes=20)),
        )
        with self.assertRaisesRegex(ex.PlanError, "future"):
            validate(plan)

    def test_small_clock_skew_tolerated(self):
        plan = make_plan(generated_at=iso(NOW + timedelta(minutes=1)))
        validate(plan)

    def test_too_long_validity_rejected(self):
        plan = make_plan(valid_until=iso(NOW + timedelta(days=30)))
        with self.assertRaisesRegex(ex.PlanError, "too long"):
            validate(plan)

    def test_replay_of_older_plan_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "older"):
            validate(make_plan(), last_generated_at=NOW)

    def test_unknown_top_level_field_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "unknown=\\['extra'\\]"):
            validate(make_plan(extra=1))

    def test_missing_field_rejected(self):
        plan = make_plan(sign=False)
        del plan["reason"]
        plan["signature"] = ex.sign_plan(plan, KEY)
        with self.assertRaisesRegex(ex.PlanError, "missing=\\['reason'\\]"):
            validate(plan)

    def test_wrong_schema_rejected(self):
        for schema in (True, 2.0, 3):
            with (
                self.subTest(schema=schema),
                self.assertRaisesRegex(ex.PlanError, "schema"),
            ):
                validate(make_plan(schema=schema))

    def test_schema1_still_accepted(self):
        self.assertEqual(validate(make_plan(schema=1))["heads"]["zone_c"], HEAT40)
        with self.assertRaises(ex.PlanError):
            validate(make_plan(schema=1, heads={"zone_c": ROOM_TARGET}))

    def test_schema2_target_head_accepted(self):
        for target in (
            ROOM_TARGET,
            dict(
                ROOM_TARGET,
                target_c=20.0,
                floor_c=19.5,
                fan_policy="fixed:1",
                night=True,
            ),
            dict(ROOM_TARGET, target_c=23.0, floor_c=23.0, fan_policy="fixed:5"),
        ):
            with self.subTest(target=target):
                plan = validate(make_plan(schema=2, heads={"zone_c": target}))
                self.assertEqual(plan["heads"]["zone_c"], target)

    def test_schema2_rejects_floor_below_target_minus_one(self):
        for floor in (20.999, 22.001, True, "21.0", None):
            with (
                self.subTest(floor=floor),
                self.assertRaisesRegex(ex.PlanError, "floor_c"),
            ):
                self._room_target(floor_c=floor)

    def test_schema2_rejects_target_out_of_range_or_grid(self):
        for target in (19.0, 23.5, 22.25, True, "22.0"):
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(ex.PlanError, "target_c"),
            ):
                self._room_target(target_c=target, floor_c=target)

    def test_schema2_night_is_independent_of_room_name(self):
        target = dict(ROOM_TARGET, night=True)
        validate(make_plan(schema=2, heads={"zone_c": target}))
        with self.assertRaisesRegex(ex.PlanError, "night"):
            validate(make_plan(schema=2, heads={"zone_b": target}))
        renamed = {"zone": HEADS["zone_c"]}
        plan = make_plan(schema=2, heads={"zone": target}, exact_heads=True)
        ex.validate_plan(raw(plan), KEY, NOW, LIM, renamed)
        with self.assertRaisesRegex(ex.PlanError, "night"):
            self._room_target(night=1)

    def test_schema2_mixed_legacy_head_ok(self):
        heads = {"zone_c": ROOM_TARGET, "zone_b": HEAT40, "zone_a": OFF}
        self.assertEqual(
            validate(make_plan(schema=2, heads=heads))["heads"], {**FULL, **heads}
        )

    def test_schema2_target_with_legacy_fields_ok(self):
        for fields in (
            HEAT40,
            {"legacy_hvac_mode": "heat"},
            {**HEAT40, "legacy_hvac_mode": "heat"},
            {"legacy_hvac_mode": "off"},
        ):
            with self.subTest(fields=fields):
                plan = self._room_target(**fields)
                self.assertEqual(plan["heads"]["zone_c"], {**ROOM_TARGET, **fields})

    def test_schema2_legacy_mode_combinations_rejected(self):
        for fields in (
            {"legacy_hvac_mode": None},
            {"legacy_hvac_mode": "cool"},
            {"legacy_hvac_mode": "off", "temperature": 23.5},
            {"legacy_hvac_mode": "off", "fan_mode": "40%"},
            {"legacy_hvac_mode": "off", **HEAT40},
            {"legacy_hvac_mode": "heat", "temperature": 23.5},
            {"fan_mode": "40%"},
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ex.PlanError, "legacy"),
            ):
                self._room_target(**fields)

    def test_schema2_rejects_bad_legacy_fields_on_targets(self):
        for fields, error in (
            ({**HEAT40, "temperature": 30.5}, "outside"),
            ({**HEAT40, "temperature": 10**400}, "outside"),
            ({**HEAT40, "temperature": 22.25}, "grid"),
            ({**HEAT40, "fan_mode": "30%"}, "fan_mode"),
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ex.PlanError, error),
            ):
                self._room_target(**fields)

    def test_schema2_rejects_missing_or_unknown_target_fields(self):
        for field in ("target_c", "floor_c", "fan_policy", "night"):
            target = {key: value for key, value in ROOM_TARGET.items() if key != field}
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ex.PlanError, "fields"),
            ):
                validate(make_plan(schema=2, heads={"zone_c": target}))
        with self.assertRaisesRegex(ex.PlanError, "fields"):
            self._room_target(swing_mode="on")

    def test_schema2_rejects_invalid_fan_policy(self):
        for policy in ("auto", "fixed:0", "fixed:6", []):
            with (
                self.subTest(policy=policy),
                self.assertRaisesRegex(ex.PlanError, "fan_policy"),
            ):
                self._room_target(fan_policy=policy)

    def _room_target(self, **fields):
        target = {**ROOM_TARGET, **fields}
        return validate(make_plan(schema=2, heads={"zone_c": target}))

    def test_partial_plan_rejected(self):
        plan = make_plan(heads={"zone_c": HEAT40}, exact_heads=True)
        with self.assertRaisesRegex(ex.PlanError, "missing"):
            validate(plan)

    def test_unknown_head_rejected(self):
        heads = {"keller": {"hvac_mode": "off"}}
        with self.assertRaisesRegex(ex.PlanError, "unknown head"):
            validate(make_plan(heads=heads))

    def test_unknown_head_field_rejected(self):
        heads = {
            "zone_c": {
                "hvac_mode": "heat",
                "temperature": 22.0,
                "fan_mode": "auto",
                "swing_mode": "on",
            }
        }
        with self.assertRaisesRegex(ex.PlanError, "exactly"):
            validate(make_plan(heads=heads))

    def _head(self, **h):
        base = {"hvac_mode": "heat", "temperature": 22.0, "fan_mode": "auto"}
        base.update(h)
        return make_plan(heads={"zone_c": base})

    def test_cool_rejected_whole_plan(self):
        with self.assertRaisesRegex(ex.PlanError, "hvac_mode 'cool'"):
            validate(self._head(hvac_mode="cool"))

    def test_out_of_device_range_rejected_not_clamped(self):
        with self.assertRaisesRegex(ex.PlanError, "outside"):
            validate(self._head(temperature=30.5))
        with self.assertRaisesRegex(ex.PlanError, "outside"):
            validate(self._head(temperature=15.5))

    def test_off_grid_setpoint_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "grid"):
            validate(self._head(temperature=22.3))

    def test_bool_setpoint_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "not a number"):
            validate(self._head(temperature=True))

    def test_fan_30_percent_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "fan_mode '30%'"):
            validate(self._head(fan_mode="30%"))

    def test_off_with_extra_fields_rejected(self):
        plan = make_plan(heads={"zone_c": {"hvac_mode": "off", "temperature": 22}})
        with self.assertRaisesRegex(ex.PlanError, "no other fields"):
            validate(plan)

    def test_one_bad_head_rejects_good_heads_too(self):
        heads = {
            "zone_c": {
                "hvac_mode": "heat",
                "temperature": 22.0,
                "fan_mode": "auto",
            },
            "zone_a": {"hvac_mode": "dry"},
        }
        with self.assertRaises(ex.PlanError):
            validate(make_plan(heads=heads))

    def test_unknown_plan_mode_and_arm_rejected(self):
        with self.assertRaisesRegex(ex.PlanError, "plan mode"):
            validate(make_plan(mode="live"))
        block = dict(make_plan()["block"], arm="fan_99")
        with self.assertRaisesRegex(ex.PlanError, "unknown arm"):
            validate(make_plan(block=block))

    def test_duplicate_keys_and_nan_rejected(self):
        body = raw(make_plan())[:-1] + b', "schema": 1}'
        with self.assertRaisesRegex(ex.PlanError, "duplicate"):
            ex.validate_plan(body, KEY, NOW, LIM, HEADS)
        with self.assertRaisesRegex(ex.PlanError, "non-finite"):
            ex.validate_plan(b'{"a": NaN}', KEY, NOW, LIM, HEADS)

    def test_naive_timestamp_rejected(self):
        plan = make_plan(generated_at="2026-11-02T17:59:00")
        with self.assertRaisesRegex(ex.PlanError, "tz-aware"):
            validate(plan)


# --------------------------------------------------------------------------
# decide
# --------------------------------------------------------------------------


def plan_for(**heads):
    return validate(make_plan(heads=heads))


def commit(state, actions, verified=True):
    """Simulate successful calls (+ confirmed read-back) for ``actions``."""
    for a in actions:
        state = ex.apply_commit(state, a.get("on_call"))
        if verified:
            state = ex.apply_commit(state, a.get("on_verify"))
    return state


class DecideTest(unittest.TestCase):
    def test_room_control_uses_time_weighted_temperature_for_a_two_minute_pulse(self):
        samples = tuple(
            (NOW - timedelta(minutes=age), value)
            for age, value in ((10, 22), (6, 22), (2, 22.5), (0, 22.5))
        )
        inp = ex.RoomInput(
            now=NOW,
            temps=samples,
            outdoor_c=5,
            setpoint_c=22,
            heating=True,
            fan_level=1,
            fan_levels=5,
            max_fan_level=5,
            clamp=(16.0, 30.0),
            learning_allowed=False,
            damp_until=None,
        )
        target = validate(make_plan(schema=2, heads={"zone_c": ROOM_TARGET}))
        _, decisions, _ = run_decide(
            target,
            rooms={"zone_c": (inp, ex.FAN_LEVELS)},
            sensors={"zone_c": sensor(22.5, 0)},
            dry_run=False,
        )
        regulated = next(item for item in decisions if item["kind"] == "regulator")
        self.assertAlmostEqual(regulated["control_temp_c"], 22.1)
        self.assertEqual(regulated["room_temp_c"], 22.5)

    def test_emergency_uses_cold_raw_value_despite_warm_observation_window(self):
        head = "zone_c"
        inp = ex.RoomInput(
            now=NOW,
            temps=tuple(
                (NOW - timedelta(minutes=age), value)
                for age, value in ((10, 22), (6, 22), (2, 22), (0, 20.8))
            ),
            outdoor_c=5,
            setpoint_c=22,
            heating=False,
            fan_level=1,
            fan_levels=5,
            max_fan_level=5,
            clamp=(16.0, 30.0),
            learning_allowed=False,
            damp_until=None,
        )
        self.assertAlmostEqual(ex.time_weighted_temperature(inp.temps, NOW, 600), 22)
        target = validate(make_plan(schema=2, heads={head: ROOM_TARGET}))
        actions, _, _ = run_decide(
            target,
            rooms={head: (inp, ex.FAN_LEVELS)},
            climate={head: clim(hvac="off")},
            sensors={head: sensor(20.8, 0)},
            dry_run=False,
        )
        self.assertEqual(actions[0]["kind"], "emergency")

    def selection(
        self, value, hvac, *, reported=5, paused=False, member=False, quiet=False
    ):
        head = "zone_c"
        target = {**ROOM_TARGET, "legacy_hvac_mode": "off"}
        if member is not None:
            target["in_set"] = member
        if quiet:
            target["quiet"] = True
        inp = ex.RoomInput(
            now=NOW,
            temps=((NOW - timedelta(minutes=reported), value),),
            outdoor_c=5.0,
            setpoint_c=22.0,
            heating=hvac == "heat",
            fan_level=1,
            fan_levels=5,
            max_fan_level=5,
            clamp=(16.0, 30.0),
            learning_allowed=False,
            damp_until=None,
        )
        state = ex.default_state(NOW)
        if paused:
            state["paused"][head] = iso(NOW + timedelta(hours=4))
        if value < 21.5:
            state["last_change"][head] = iso(NOW)
            state["last_mode_change"][head] = iso(NOW)
        return run_decide(
            validate(make_plan(schema=2, heads={head: target})),
            climate={head: clim(hvac=hvac)},
            sensors={head: {**sensor(value, 5), "reported_age_min": reported}},
            state=state,
            rooms={head: (inp, ex.FAN_LEVELS)},
            dry_run=False,
        )

    def test_out_of_set_head_switched_off_when_warm(self):
        actions, _, _ = self.selection(22.1, "heat")
        self.assertEqual(actions[0]["target"], OFF)

    def test_out_of_set_head_stays_off_above_floor(self):
        actions, _, _ = self.selection(21.7, "off")
        self.assertEqual(actions, [])

    def test_out_of_set_head_heats_below_floor(self):
        actions, _, _ = self.selection(21.4, "off")
        self.assertEqual(actions[0]["target"]["hvac_mode"], "heat")

    def test_out_of_set_stale_sensor_heats(self):
        actions, _, _ = self.selection(22.1, "off", reported=31)
        self.assertEqual(actions[0]["target"]["hvac_mode"], "heat")
        actions, _, _ = self.selection(22.1, "heat", reported=31)
        self.assertFalse(
            any(action["target"]["hvac_mode"] == "off" for action in actions)
        )

    def test_office_night_plan_floor_sets_emergency_threshold(self):
        head = "zone_b"
        target = dict(
            ROOM_TARGET, in_set=False, legacy_hvac_mode="off", floor_c=20, target_c=20.5
        )
        plan = validate(make_plan(schema=2, heads={head: target}))
        actions, _, _ = run_decide(
            plan, climate={head: clim(hvac="off")}, sensors={head: sensor(20.8, 5)}
        )
        assert actions == []
        actions, _, _ = run_decide(
            plan, climate={head: clim(hvac="off")}, sensors={head: sensor(19.4, 5)}
        )
        assert actions[0]["kind"] == "emergency"

    @patch.dict(
        HEADS,
        {
            "zone_e": {
                "climate": "climate.unit_d",
                "sensor": "sensor.room_d",
            }
        },
    )
    def test_stale_restart_respects_confirmed_mode_dwell_unless_cold(self):
        head = "zone_e"
        target = dict(ROOM_TARGET, in_set=False, legacy_hvac_mode="off")
        plan = validate(make_plan(schema=2, heads={head: target}))
        climate = {head: clim(hvac="off")}
        state = ex.default_state(NOW)
        state["last_change"][head] = state["last_mode_change"][head] = iso(
            NOW - timedelta(minutes=5)
        )
        actions, decisions, _ = run_decide(
            plan, climate=climate, sensors={head: sensor(22.5, 31)}, state=state
        )
        assert not actions
        assert any(decision["kind"] == "mode_dwell" for decision in decisions)
        actions, _, cold_state = run_decide(
            plan, climate=climate, sensors={head: sensor(21.4, 31)}, state=state
        )
        assert actions[0]["target"]["hvac_mode"] == "heat"
        actions, _, _ = run_decide(
            plan, climate=climate, sensors={head: sensor(None, None)}, state=cold_state
        )
        assert actions[0]["target"]["hvac_mode"] == "heat"
        state["last_change"][head] = state["last_mode_change"][head] = iso(
            NOW - timedelta(minutes=30)
        )
        actions, _, _ = run_decide(
            plan, climate=climate, sensors={head: sensor(22.5, 31)}, state=state
        )
        assert actions[0]["target"]["hvac_mode"] == "heat"

    def test_preheat_uses_old_floor_for_emergency_until_next_window(self):
        head = "zone_b"
        goal = dict(
            ROOM_TARGET,
            in_set=True,
            target_c=22,
            floor_c=20,
            recovery_floor_c=22,
            temperature=24,
            fan_mode="20%",
        )
        plan = validate(make_plan(schema=2, heads={head: goal}))
        actions, _, _ = run_decide(
            plan, climate={head: clim(hvac="off")}, sensors={head: sensor(20.8, 5)}
        )
        assert actions[0]["kind"] == "plan"
        assert actions[0]["target"]["temperature"] == 24
        for invalid in (
            {**goal, "in_set": False},
            {**goal, "floor_c": 22.1},
            {**goal, "recovery_floor_c": 22.5},
        ):
            with self.assertRaisesRegex(ex.PlanError, "floor_c"):
                validate(make_plan(schema=2, heads={head: invalid}))

    def test_missing_in_set_means_true(self):
        self.assertEqual(
            self.selection(22.1, "heat", member=True)[0],
            self.selection(22.1, "heat", member=None)[0],
        )

    def test_floor_below_19_rejected(self):
        target = dict(ROOM_TARGET, floor_c=18.9, target_c=19.5, in_set=False)
        with self.assertRaisesRegex(ex.PlanError, "floor_c"):
            validate(make_plan(schema=2, heads={"zone_c": target}))

    def test_paused_head_ignores_in_set(self):
        actions, _, _ = self.selection(21.4, "off", paused=True)
        self.assertEqual(actions, [])

    def test_out_of_set_quiet_head_holds_heat_after_rescue(self):
        actions, _, _ = self.selection(22.1, "heat", quiet=True)
        self.assertFalse(
            any(action["target"]["hvac_mode"] == "off" for action in actions)
        )

    def test_legacy_off_target_uses_plain_off_path_in_dry_run(self):
        head = "zone_c"
        legacy = make_plan(heads={head: OFF})
        scheduled = make_plan(
            schema=2, heads={head: {**ROOM_TARGET, "legacy_hvac_mode": "off"}}
        )
        for value, age, hvac, last_change, expected in (
            (22.5, 5, "heat", None, "plan"),
            (22.5, 5, "heat", NOW - timedelta(minutes=5), "rate_limited"),
            (22.5, 45, "heat", None, "off_refused"),
            (22.5, 45, "off", None, "off_refused"),
            (20.5, 5, "off", None, "emergency"),
        ):
            with self.subTest(value=value, age=age, hvac=hvac, expected=expected):
                room = ex.RoomInput(
                    now=NOW,
                    temps=((NOW - timedelta(minutes=age), value),),
                    outdoor_c=5.0,
                    setpoint_c=22.0,
                    heating=hvac == "heat",
                    fan_level=1,
                    clamp=(16.0, 30.0),
                    fan_levels=5,
                    max_fan_level=5,
                    learning_allowed=False,
                    damp_until=None,
                )
                state = ex.default_state(NOW)
                if last_change:
                    state["last_change"][head] = iso(last_change)
                inputs = {
                    "climate": {head: clim(hvac=hvac)},
                    "sensors": {head: sensor(value, age)},
                    "state": state,
                }
                plain_actions, plain_decisions, plain_state = run_decide(
                    legacy, **inputs
                )
                self.assertIn(
                    expected, [d["kind"] for d in plain_actions + plain_decisions]
                )
                for rooms in (None, {head: (room, ex.FAN_LEVELS)}):
                    actions, decisions, state = run_decide(
                        scheduled, rooms=rooms, dry_run=rooms is not None, **inputs
                    )
                    self.assertEqual(actions, plain_actions)
                    self.assertEqual(
                        [d for d in decisions if d["kind"] != "regulator"],
                        plain_decisions,
                    )
                    self.assertEqual(state, plain_state)

    def test_schema2_target_uses_legacy_command(self):
        legacy = dict(HEAT40, temperature=24.0)
        plan = validate(
            make_plan(schema=2, heads={"zone_c": {**ROOM_TARGET, **legacy}})
        )
        actions, _, _ = run_decide(plan)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["target"], legacy)
        self.assertEqual(
            actions[0]["calls"],
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 24.0},
                ),
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_a", "fan_mode": "40%"},
                ),
            ],
        )

    def test_schema2_target_without_legacy_command_uses_baseline_in_mixed_plan(self):
        climate = {**{h: clim() for h in HEADS}, "zone_c": clim(temp=24.0)}
        for fields in ({}, {"legacy_hvac_mode": "heat"}):
            with self.subTest(fields=fields):
                plan = validate(
                    make_plan(
                        schema=2,
                        heads={
                            "zone_c": {**ROOM_TARGET, **fields},
                            "zone_d": HEAT40,
                        },
                    )
                )
                actions, _, _ = run_decide(plan, climate=climate)
                self.assertEqual(
                    {a["head"]: a["target"] for a in actions},
                    {
                        "zone_c": clim(temp=22.0, fan=LIM.fallback_fan),
                        "zone_d": HEAT40,
                    },
                )

    def test_joint_only_holds_through_missing_or_legacy_plan(self):
        for plan in (None, plan_for(zone_c=HEAT40)):
            actions, _, _ = run_decide(plan, joint_only=True)
            self.assertEqual(actions, [])
        joint = plan_for(zone_c=HEAT40)
        joint["block"]["arm"] = ex.JOINT_MPC_ARM
        actions, _, _ = run_decide(joint, joint_only=True)
        self.assertEqual([a["head"] for a in actions], ["zone_c"])

    def test_applies_only_differences(self):
        plan = plan_for(zone_c=HEAT40)
        actions, _, _ = run_decide(plan)
        self.assertEqual(len(actions), 1)
        self.assertEqual(
            actions[0]["calls"],
            [
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_a", "fan_mode": "40%"},
                )
            ],
        )
        climate = {h: clim() for h in HEADS}
        climate["zone_c"] = clim(fan="40%")
        actions, _, _ = run_decide(plan, climate=climate)
        self.assertEqual(actions, [])

    def test_call_order_mode_then_temp_then_fan(self):
        plan = plan_for(zone_b={**HEAT40, "temperature": 23.0})
        climate = {h: clim() for h in HEADS}
        climate["zone_b"] = clim("off", None, None)
        actions, _, _ = run_decide(plan, climate=climate)
        self.assertEqual(
            [c[0] for c in actions[0]["calls"]],
            [
                "climate/set_hvac_mode",
                "climate/set_temperature",
                "climate/set_fan_mode",
            ],
        )

    def test_off_allowed_when_fresh_and_warm(self):
        plan = plan_for(zone_d=OFF)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_d"] = sensor(22.0, 30.0)
        actions, _, _ = run_decide(plan, sensors=sensors)
        self.assertEqual(
            actions[0]["calls"],
            [
                (
                    "climate/set_hvac_mode",
                    {"entity_id": "climate.unit_c", "hvac_mode": "off"},
                )
            ],
        )

    def test_off_refused_when_sensor_stale(self):
        plan = plan_for(zone_d=OFF)
        for s in (sensor(22.5, 31.0), sensor(None, None), sensor(22.5, None)):
            sensors = {h: sensor() for h in HEADS}
            sensors["zone_d"] = s
            actions, decisions, _ = run_decide(plan, sensors=sensors)
            self.assertEqual(actions, [], s)
            self.assertEqual(decisions[0]["kind"], "off_refused")

    def test_off_refused_when_room_below_off_min(self):
        plan = plan_for(zone_d=OFF)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_d"] = sensor(21.0)  # >= 21.0: off allowed (coasting)
        actions, _, _ = run_decide(plan, sensors=sensors)
        self.assertEqual(actions[0]["target"]["hvac_mode"], "off")
        sensors["zone_d"] = sensor(20.95)  # below: emergency_low wins
        actions, _, _ = run_decide(plan, sensors=sensors)
        self.assertEqual(actions[0]["kind"], "emergency")

    def test_head_limits_lower_the_eg_floor_only(self):
        head_lim, errors = ex.head_limits_from_args(
            {"zone_c": {"emergency_low": 19.5, "off_min_room_temp": 19.5}},
            ex.Limits(),
        )
        self.assertEqual(errors, [])
        plan = plan_for(zone_c=OFF, zone_d=OFF)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(19.8)
        sensors["zone_d"] = sensor(19.8)
        actions, _, _ = run_decide(plan, sensors=sensors, head_lim=head_lim)
        kinds = {a["head"]: (a["kind"], a["target"]["hvac_mode"]) for a in actions}
        self.assertEqual(kinds["zone_c"], ("plan", "off"))
        self.assertEqual(kinds["zone_d"], ("emergency", "heat"))

    def test_head_limits_reject_out_of_envelope(self):
        for bad in (
            {"zone_c": {"emergency_low": 18.5}},
            {"zone_c": {"setpoint_max": 25}},
            {"zone_c": {"emergency_low": True}},
        ):
            head_lim, errors = ex.head_limits_from_args(bad, ex.Limits())
            self.assertEqual(head_lim, {})
            self.assertEqual(len(errors), 1)

    def test_off_refused_while_already_off_turns_baseline_on(self):
        plan = plan_for(zone_d=OFF)
        climate = {h: clim() for h in HEADS}
        climate["zone_d"] = clim("off", None, None)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_d"] = sensor(21.6, age=45)  # stale: off refused
        actions, _, _ = run_decide(plan, climate=climate, sensors=sensors)
        self.assertEqual(actions[0]["kind"], "off_refused")
        self.assertEqual(actions[0]["target"], clim("heat", 22.0, "auto"))

    def test_stale_return_air_off_does_not_restart_heat(self):
        climate = {h: clim() for h in HEADS}
        climate["zone_a"] = clim("off", None, None)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_a"] = sensor(23.0, None)
        for target in (
            {"hvac_mode": "off"},
            {"hvac_mode": "heat", "temperature": 22, "fan_mode": "40%"},
        ):
            plan = plan_for(zone_a=target)
            actions, _, _ = run_decide(plan, climate=climate, sensors=sensors)
            self.assertNotIn("zone_a", [a["head"] for a in actions])

    def test_regular_mode_dwell_uses_confirmed_changes(self):
        state = ex.default_state(NOW - timedelta(hours=2))
        state["last_mode_change"] = {"zone_c": ex.to_iso(NOW - timedelta(minutes=20))}
        sensors = {h: sensor(23.0) for h in HEADS}
        actions, decisions, _ = run_decide(
            plan_for(zone_c={"hvac_mode": "off"}), state=state, sensors=sensors
        )
        self.assertNotIn("zone_c", [a["head"] for a in actions])
        self.assertIn("mode_dwell", [d["kind"] for d in decisions])

    def test_mode_transition_marker_only_committed_after_verification(self):
        actions, _, st = run_decide(
            plan_for(zone_c={"hvac_mode": "off"}),
            sensors={h: sensor(23.0) for h in HEADS},
        )
        self.assertEqual(st["last_mode_change"], {})
        failed = commit(st, actions, verified=False)
        self.assertEqual(failed["last_mode_change"], {})
        verified = commit(st, actions)
        self.assertIn("zone_c", verified["last_mode_change"])
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "state.json")
            ex.save_state(path, verified)
            loaded, _ = ex.load_state(path, NOW)
        self.assertEqual(loaded["last_mode_change"], verified["last_mode_change"])

    def test_cold_emergency_bypasses_mode_dwell(self):
        state = ex.default_state(NOW - timedelta(hours=2))
        state["last_mode_change"] = {"zone_c": ex.to_iso(NOW - timedelta(minutes=1))}
        climate = {h: clim() for h in HEADS}
        climate["zone_c"] = clim("off", None, None)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(20.0)
        actions, _, _ = run_decide(None, climate=climate, sensors=sensors, state=state)
        self.assertEqual(
            [(a["head"], a["kind"]) for a in actions], [("zone_c", "emergency")]
        )

    def test_signed_plans_cover_every_supported_arm(self):
        for arm in ex.DEFAULT_ARMS:
            plan = make_plan()
            plan["block"]["arm"] = arm
            plan["signature"] = ex.sign_plan(plan, KEY)
            validate(plan)

    def test_emergency_low(self):
        plan = plan_for(zone_c=HEAT40)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(20.9)
        state = ex.default_state(NOW)
        state["last_change"]["zone_c"] = ex.to_iso(NOW - timedelta(minutes=1))
        actions, decisions, st = run_decide(plan, sensors=sensors, state=state)
        self.assertEqual(actions[0]["kind"], "emergency")  # bypasses rate limit
        self.assertEqual(actions[0]["target"], clim("heat", 22.5, "auto"))
        self.assertEqual(decisions[0]["kind"], "emergency")
        # exclusion only once the action is confirmed
        self.assertEqual(st["excluded"], {})
        st = commit(st, actions)
        self.assertEqual(st["excluded"]["zone_c"], ex.to_iso(NOW + timedelta(hours=2)))
        # excluded for 2 h: plan is not applied even if sensor recovered
        later = NOW + timedelta(minutes=119)
        actions, _, _ = run_decide(
            validate(make_plan(now=later, heads={"zone_c": HEAT40}), now=later),
            state=st,
            now=later,
        )
        self.assertEqual(actions, [])
        after = NOW + timedelta(hours=2, minutes=1)
        actions, _, _ = run_decide(
            validate(make_plan(now=after, heads={"zone_c": HEAT40}), now=after),
            state=st,
            now=after,
        )
        self.assertEqual(actions[0]["kind"], "plan")

    def test_emergency_low_turns_off_unit_on(self):
        climate = {h: clim() for h in HEADS}
        climate["zone_a"] = clim("off", None, None)
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_a"] = sensor(20.5)
        actions, _, _ = run_decide(None, climate=climate, sensors=sensors)
        self.assertEqual(actions[0]["calls"][0][1]["hvac_mode"], "heat")

    def test_emergency_boundaries(self):
        for value in (21.0, 23.5):
            sensors = {h: sensor() for h in HEADS}
            sensors["zone_c"] = sensor(value)
            actions, _, _ = run_decide(plan_for(zone_c=HEAT40), sensors=sensors)
            self.assertEqual(actions[0]["kind"], "plan", value)

    def test_emergency_high(self):
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(23.6)
        state = ex.default_state(NOW - timedelta(hours=10))
        state["high_since"]["zone_b"] = ex.to_iso(NOW - timedelta(minutes=20))
        actions, _, st = run_decide(
            plan_for(zone_c=HEAT40), sensors=sensors, state=state
        )
        emerg = [a for a in actions if a["head"] == "zone_b"][0]
        self.assertEqual(emerg["kind"], "emergency")
        self.assertEqual(emerg["target"], {"hvac_mode": "off"})
        self.assertIn("zone_b", commit(st, actions)["excluded"])

    def test_short_warm_air_spike_is_no_emergency(self):
        # the zone C sensor reads the unit's warm air for ~10 min after a start
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(23.7)
        actions, decisions, st = run_decide(plan_for(zone_c=HEAT40), sensors=sensors)
        self.assertNotIn("emergency", [a["kind"] for a in actions])
        self.assertIn("high_wait", [d["kind"] for d in decisions])
        self.assertEqual(st["high_since"]["zone_c"], ex.to_iso(NOW))
        later = NOW + timedelta(minutes=10)
        st = commit(st, actions)
        actions, _, st = run_decide(
            plan_for(zone_c=HEAT40), sensors=sensors, state=st, now=later
        )
        self.assertNotIn("emergency", [a["kind"] for a in actions])
        sensors["zone_c"] = sensor(22.0)  # spike over: the clock restarts
        _, _, st = run_decide(
            plan_for(zone_c=HEAT40), sensors=sensors, state=st, now=later
        )
        self.assertNotIn("zone_c", st["high_since"])

    def test_fallback_fan_is_configurable(self):
        lim, errors = ex.limits_from_args({"fallback_fan": "20%"})
        self.assertEqual((lim.fallback_fan, errors), ("20%", []))
        lim, errors = ex.limits_from_args({"fallback_fan": "turbo"})
        self.assertEqual((lim, len(errors)), (ex.Limits(), 1))
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(20.5)
        actions, _, _ = run_decide(
            plan_for(zone_c=HEAT40),
            sensors=sensors,
            lim=ex.Limits(fallback_fan="20%"),
        )
        emerg = [a for a in actions if a["head"] == "zone_b"][0]
        self.assertEqual(emerg["target"], clim("heat", 22.5, "20%"))

    def test_emergency_high_return_air_threshold_is_25(self):
        for value, expect in ((24.9, []), (25.0, []), (25.1, ["zone_a"])):
            sensors = {h: sensor() for h in HEADS}
            sensors["zone_a"] = sensor(value)  # zone_a: no room sensor
            state = ex.default_state(NOW - timedelta(hours=10))
            state["high_since"]["zone_a"] = ex.to_iso(NOW - timedelta(minutes=30))
            actions, _, _ = run_decide(None, sensors=sensors, state=state)
            self.assertEqual([a["head"] for a in actions], expect, value)

    def test_shadow_plan_blocks_even_emergencies(self):
        plan = validate(make_plan(mode="shadow"))
        sensors = {h: sensor(19.0) for h in HEADS}
        state = ex.default_state(NOW - timedelta(hours=5))
        actions, _, _ = run_decide(plan, sensors=sensors, state=state)
        self.assertEqual(actions, [])
        # planner silent after a shadow plan: still hands-off (also no baseline)
        state["plan_mode"] = "shadow"
        actions, _, _ = run_decide(None, sensors=sensors, state=state)
        self.assertEqual(actions, [])
        state["plan_mode"] = "experiment"
        actions, _, _ = run_decide(None, sensors=sensors, state=state)
        self.assertEqual(len(actions), len(HEADS))

    def test_unconfirmed_emergency_is_retried(self):
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(20.0)
        actions, _, st = run_decide(None, sensors=sensors)
        st = commit(st, actions, verified=False)  # call ok, read-back failed
        self.assertEqual(st["excluded"], {})
        t = NOW + timedelta(minutes=ex.EMERGENCY_RETRY_MIN)
        actions, _, _ = run_decide(None, sensors=sensors, state=st, now=t)
        self.assertEqual([a["kind"] for a in actions], ["emergency"])

    def test_emergency_ignores_stale_sensor(self):
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(19.0, 45.0)
        actions, _, _ = run_decide(None, sensors=sensors)
        self.assertEqual(actions, [])

    def test_rate_limit(self):
        plan = plan_for(zone_c=HEAT40)
        actions, _, st = run_decide(plan)
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(actions[0]["calls"]), 1)
        # combined change (mode + temp + fan) is ONE change ...
        climate = {h: clim() for h in HEADS}
        climate["zone_c"] = clim("off", None, None)
        st2 = ex.default_state(NOW)
        acts, _, st2 = run_decide(plan, climate=climate, state=st2)
        self.assertEqual(len(acts), 1)
        self.assertEqual(len(acts[0]["calls"]), 3)
        st2 = commit(st2, acts)
        # ... and blocks further changes for 15 min
        for minutes, expect in ((1, 0), (14.9, 0), (15, 1)):
            t = NOW + timedelta(minutes=minutes)
            p = validate(make_plan(now=t, heads={"zone_c": HEAT40}), now=t)
            acts, dec, _ = run_decide(p, state=st2, now=t)
            self.assertEqual(len(acts), expect, minutes)
            if not expect:
                self.assertEqual(dec[0]["kind"], "rate_limited")

    def test_stale_plan_baseline_exactly_once(self):
        state = ex.default_state(NOW - timedelta(hours=5))
        state["last_valid_plan_at"] = ex.to_iso(NOW - timedelta(minutes=44.9))
        climate = {h: clim(fan="60%") for h in HEADS}
        actions, _, _ = run_decide(None, climate=climate, state=state)
        self.assertEqual(actions, [])
        state["last_valid_plan_at"] = ex.to_iso(NOW - timedelta(minutes=45))
        actions, _, st = run_decide(None, climate=climate, state=state)
        self.assertEqual(sorted(a["head"] for a in actions), sorted(HEADS))
        self.assertTrue(all(a["kind"] == "baseline" for a in actions))
        self.assertEqual(actions[0]["target"], clim("heat", 22.0, "auto"))
        st = commit(st, actions)
        later = NOW + timedelta(hours=1)
        actions, _, _ = run_decide(None, climate=climate, state=st, now=later)
        self.assertEqual(actions, [])

    def test_failed_baseline_is_retried(self):
        state = ex.default_state(NOW - timedelta(hours=5))
        climate = {h: clim(fan="60%") for h in HEADS}
        actions, _, st = run_decide(None, climate=climate, state=state)
        self.assertEqual(st["baseline_done"], [])  # nothing marked before success
        # call_service raised: no commit at all -> retried next cycle
        t = NOW + timedelta(minutes=5)
        actions, _, st = run_decide(None, climate=climate, state=st, now=t)
        self.assertEqual(len(actions), len(HEADS))
        # calls returned but read-back failed -> retried after the rate limit
        st = commit(st, actions, verified=False)
        t = NOW + timedelta(minutes=21)
        actions, _, _ = run_decide(None, climate=climate, state=st, now=t)
        self.assertEqual(len(actions), len(HEADS))

    def test_stale_without_any_plan_counts_from_start(self):
        state = ex.default_state(NOW - timedelta(minutes=46))
        actions, _, _ = run_decide(
            None, climate={h: clim(temp=23.0) for h in HEADS}, state=state
        )
        self.assertEqual(len(actions), len(HEADS))

    def test_stale_baseline_retried_when_rate_limited(self):
        state = ex.default_state(NOW - timedelta(hours=5))
        state["last_change"]["zone_c"] = ex.to_iso(NOW - timedelta(minutes=5))
        climate = {h: clim(fan="60%") for h in HEADS}
        actions, _, st = run_decide(None, climate=climate, state=state)
        self.assertNotIn("zone_c", [a["head"] for a in actions])
        st = commit(st, actions)
        t = NOW + timedelta(minutes=10)
        actions, _, _ = run_decide(None, climate=climate, state=st, now=t)
        self.assertEqual([a["head"] for a in actions], ["zone_c"])

    def test_modes_aus_and_schatten_never_act(self):
        sensors = {h: sensor(19.0) for h in HEADS}
        state = ex.default_state(NOW - timedelta(hours=5))
        for mode in ("aus", "schatten", None, "garbage"):
            actions, _, _ = run_decide(
                plan_for(zone_c=HEAT40), sensors=sensors, mode=mode, state=state
            )
            self.assertEqual(actions, [], mode)

    def test_shadow_plan_does_not_act(self):
        plan = validate(make_plan(mode="shadow", heads={"zone_c": HEAT40}))
        actions, _, _ = run_decide(plan)
        self.assertEqual(actions, [])

    def test_paused_head_untouched_even_in_emergency(self):
        state = ex.default_state(NOW)
        state["paused"]["zone_c"] = ex.to_iso(NOW + timedelta(hours=1))
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_c"] = sensor(20.0)
        actions, _, _ = run_decide(
            plan_for(zone_c=HEAT40), sensors=sensors, state=state
        )
        self.assertEqual(actions, [])

    # -- F01: shared outdoor unit, no heating while another head cools ------

    def _cooling_eg(self, table):
        state = ex.default_state(NOW - timedelta(hours=10))
        state[table]["zone_c"] = ex.to_iso(NOW + timedelta(hours=4))
        climate = {h: clim("off", None, None) for h in HEADS}
        climate["zone_c"] = clim("cool", 24.0, "auto")
        return state, climate

    def test_no_heat_plan_while_other_head_cools(self):
        for table in ("paused", "excluded"):
            state, climate = self._cooling_eg(table)
            plan = plan_for(zone_c=HEAT40, zone_d=OFF)
            climate["zone_d"] = clim()  # heating -> plan 'off' still allowed
            actions, decisions, st = run_decide(plan, climate=climate, state=state)
            self.assertEqual(
                [(a["head"], a["target"]["hvac_mode"]) for a in actions],
                [("zone_d", "off")],
                table,
            )
            conflicts = {d["head"] for d in decisions if d["kind"] == "mode_conflict"}
            self.assertEqual(conflicts, set(HEADS) - {"zone_c", "zone_d"})
            self.assertIn("zone_c", decisions[0]["reason"])
            self.assertNotIn("zone_b", st["expected"])

    def test_no_cold_fallback_heat_while_other_head_cools(self):
        state, climate = self._cooling_eg("paused")
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(20.0)
        actions, decisions, st = run_decide(
            None, climate=climate, sensors=sensors, state=state
        )
        self.assertEqual(actions, [])
        self.assertIn(
            ("zone_b", "mode_conflict"),
            [(d["head"], d["kind"]) for d in decisions],
        )
        self.assertNotIn("zone_b", st["emergency"])  # no attempt counted
        # conflict gone (zone C back to off): the fallback fires
        climate["zone_c"] = clim("off", None, None)
        actions, _, _ = run_decide(None, climate=climate, sensors=sensors, state=st)
        self.assertEqual(
            [a["head"] for a in actions if a["kind"] == "emergency"],
            ["zone_b"],
        )

    # -- F02: exclusion blocks plan commands, not new comfort emergencies ---

    def test_cold_emergency_during_exclusion_after_high_emergency(self):
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(23.8)
        state = ex.default_state(NOW - timedelta(hours=10))
        state["high_since"]["zone_b"] = ex.to_iso(NOW - timedelta(minutes=30))
        actions, _, st = run_decide(None, sensors=sensors, state=state)
        self.assertEqual([a["target"] for a in actions], [{"hvac_mode": "off"}])
        st = commit(st, actions)
        self.assertIn("zone_b", st["excluded"])
        climate = {h: clim() for h in HEADS}
        climate["zone_b"] = clim("off", None, None)
        sensors["zone_b"] = sensor(20.0)
        t = NOW + timedelta(minutes=30)
        actions, _, _ = run_decide(
            plan_for(zone_c=FULL["zone_c"]),
            climate=climate,
            sensors=sensors,
            state=st,
            now=t,
        )
        self.assertEqual(
            [(a["head"], a["kind"], a["target"]["hvac_mode"]) for a in actions],
            [("zone_b", "emergency", "heat")],
        )

    def test_high_emergency_during_exclusion_after_cold_emergency(self):
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(20.0)
        actions, _, st = run_decide(None, sensors=sensors)
        st = commit(st, actions)
        self.assertIn("zone_b", st["excluded"])
        climate = {h: clim() for h in HEADS}
        climate["zone_b"] = clim("heat", 22.5, "auto")
        sensors["zone_b"] = sensor(23.8)
        t1 = NOW + timedelta(minutes=20)
        actions, decisions, st = run_decide(
            None, climate=climate, sensors=sensors, state=st, now=t1
        )
        self.assertEqual(actions, [])
        self.assertIn("high_wait", [d["kind"] for d in decisions])
        t2 = t1 + timedelta(minutes=LIM.emergency_high_minutes)
        actions, _, _ = run_decide(
            None, climate=climate, sensors=sensors, state=st, now=t2
        )
        self.assertEqual(
            [(a["head"], a["kind"], a["target"]) for a in actions],
            [("zone_b", "emergency", {"hvac_mode": "off"})],
        )

    def test_failed_cold_episode_does_not_block_high_emergency(self):
        state = ex.default_state(NOW - timedelta(hours=10))
        state["emergency"]["zone_b"] = {
            "attempts": ex.MAX_EMERGENCY_ATTEMPTS,
            "last_attempt": ex.to_iso(NOW),
            "gave_up": True,
            "direction": "heat",
        }
        state["high_since"]["zone_b"] = ex.to_iso(NOW - timedelta(minutes=30))
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(23.8)
        actions, _, st = run_decide(None, sensors=sensors, state=state)
        self.assertEqual([a["target"] for a in actions], [{"hvac_mode": "off"}])
        self.assertEqual(st["emergency"]["zone_b"]["attempts"], 1)

    def test_cold_reading_resets_high_temperature_timer(self):
        state = ex.default_state(NOW - timedelta(hours=10))
        state["high_since"]["zone_b"] = ex.to_iso(NOW - timedelta(minutes=30))
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(20.0)
        _, _, st = run_decide(None, sensors=sensors, state=state)
        self.assertNotIn("zone_b", st["high_since"])

    def test_same_emergency_during_exclusion_neither_resent_nor_extended(self):
        sensors = {h: sensor() for h in HEADS}
        sensors["zone_b"] = sensor(20.0)
        actions, _, st = run_decide(None, sensors=sensors)
        st = commit(st, actions)
        until = st["excluded"]["zone_b"]
        climate = {h: clim() for h in HEADS}
        climate["zone_b"] = clim("heat", 22.5, "auto")  # at fallback
        t = NOW + timedelta(minutes=30)
        actions, _, st2 = run_decide(
            None, climate=climate, sensors=sensors, state=st, now=t
        )
        self.assertEqual(actions, [])
        self.assertEqual(st2["excluded"]["zone_b"], until)

    def test_unavailable_climate_skipped(self):
        climate = {h: clim() for h in HEADS}
        climate["zone_c"] = None
        actions, decisions, _ = run_decide(plan_for(zone_c=HEAT40), climate=climate)
        self.assertEqual(actions, [])
        self.assertEqual(decisions[0]["reason"], "climate entity unavailable")

    def test_action_records_expected_values(self):
        _, _, st = run_decide(plan_for(zone_c=HEAT40))
        exp = st["expected"]["zone_c"]
        self.assertEqual(exp["fan_mode"], "40%")
        self.assertEqual(exp["until"], ex.to_iso(NOW + timedelta(seconds=60)))


# --------------------------------------------------------------------------
# override detection
# --------------------------------------------------------------------------


class OverrideTest(unittest.TestCase):
    def test_manual_change_pauses_4h(self):
        st = ex.default_state(NOW)
        st["room_regulator"]["zone_c"] = {"last_step_at": None}
        old = climate_ha(temp=22.0)
        new = climate_ha(temp=24.0, user_id="human")
        ovr, reason, st = ex.classify_change("zone_c", old, new, st, NOW, LIM)
        self.assertTrue(ovr)
        self.assertIn("human", reason)
        self.assertEqual(st["room_regulator"]["zone_c"]["last_step_at"], ex.to_iso(NOW))
        self.assertEqual(st["paused"]["zone_c"], ex.to_iso(NOW + timedelta(hours=4)))
        # paused head gets nothing for 4 h, then resumes
        for minutes, n in ((239, 0), (241, 1)):
            t = NOW + timedelta(minutes=minutes)
            p = validate(make_plan(now=t, heads={"zone_c": HEAT40}), now=t)
            acts, _, _ = run_decide(p, state=st, now=t)
            self.assertEqual(len(acts), n, minutes)

    def test_unattributed_change_is_override(self):
        st = ex.default_state(NOW)
        ovr, _, _ = ex.classify_change(
            "zone_c", climate_ha(), climate_ha(hvac="off"), st, NOW, LIM
        )
        self.assertTrue(ovr)

    def test_own_expected_change_not_override(self):
        _, _, st = run_decide(plan_for(zone_c=HEAT40))
        new = climate_ha(fan="40%", user_id="someone-not-learned")
        ovr, _, st2 = ex.classify_change(
            "zone_c", climate_ha(), new, st, NOW + timedelta(seconds=5), LIM
        )
        self.assertFalse(ovr)
        self.assertEqual(st2["paused"], {})
        # after the 60 s window the same unexpected value counts as override
        ovr, _, _ = ex.classify_change(
            "zone_c", climate_ha(), new, st, NOW + timedelta(seconds=61), LIM
        )
        self.assertTrue(ovr)

    def test_own_user_id_not_override(self):
        st = ex.default_state(NOW)
        st["ad_user_id"] = "ad"
        ovr, _, _ = ex.classify_change(
            "zone_c",
            climate_ha(),
            climate_ha(temp=23.0, user_id="ad"),
            st,
            NOW,
            LIM,
        )
        self.assertFalse(ovr)

    def test_irrelevant_changes_ignored(self):
        st = ex.default_state(NOW)
        cases = [
            (climate_ha(cur=21.0), climate_ha(cur=21.5, user_id="x")),  # sensor only
            (ha_state("unavailable"), climate_ha(temp=24.0)),  # reconnect
            (
                climate_ha(hvac="off", temp=None, fan=None),
                climate_ha("off", 24.0, "auto"),
            ),
        ]
        for old, new in cases:
            ovr, _, _ = ex.classify_change("zone_c", old, new, st, NOW, LIM)
            self.assertFalse(ovr, (old, new))

    def test_track_return_air(self):
        st = ex.default_state(NOW)
        st = ex.track_return_air(st, "zone_a", 21.0, NOW)
        self.assertIsNone(ex.return_air_view(st, "zone_a", NOW)["age_min"])
        t = NOW + timedelta(minutes=10)
        st = ex.track_return_air(st, "zone_a", 21.0, t)  # unchanged
        self.assertIsNone(ex.return_air_view(st, "zone_a", t)["age_min"])
        st = ex.track_return_air(st, "zone_a", 21.5, t)
        later = t + timedelta(minutes=5)
        st = ex.track_return_air(st, "zone_a", 21.5, later)
        self.assertEqual(ex.return_air_view(st, "zone_a", later)["age_min"], 5.0)

    def test_extract_user_id(self):
        res = {"result": {"context": {"id": "1", "user_id": "u1"}}}
        self.assertEqual(ex.extract_user_id(res), "u1")
        self.assertIsNone(ex.extract_user_id(None))


# --------------------------------------------------------------------------
# mode transitions, persistence, limits
# --------------------------------------------------------------------------


SNAP = {"climate.unit_a": clim("heat", 21.0, "auto")}


def transition(prev, mode, state, scene_exists=True, now=NOW, decisions=None):
    acts, dec, st = ex.mode_transition(
        prev=prev,
        mode=mode,
        state=state,
        heads=HEADS,
        snapshot_states=SNAP,
        scene_exists=scene_exists,
        scene_id="ac_optimizer_takeover",
        now=now,
        lim=LIM,
    )
    if decisions is not None:
        decisions.extend(dec)
    return acts, st


class ModeTransitionTest(unittest.TestCase):
    def test_snapshot_on_takeover_and_restore_on_aus_once(self):
        st = ex.default_state(NOW)
        st["paused"]["zone_c"] = ex.to_iso(NOW + timedelta(hours=1))
        acts, st = transition("aus", "versuch", st)
        self.assertEqual(acts[0]["calls"][0][0], "scene/create")
        data = acts[0]["calls"][0][1]
        self.assertEqual(data["scene_id"], "ac_optimizer_takeover")
        self.assertEqual(
            sorted(data["snapshot_entities"]),
            sorted(h["climate"] for h in HEADS.values()),
        )
        self.assertEqual(st["snapshot"]["states"], SNAP)
        self.assertEqual(st["last_mode"], "versuch")
        # re-entering versuch while snapshot exists: no second snapshot
        acts, st = transition("schatten", "versuch", st)
        self.assertEqual(acts, [])
        acts, st = transition("versuch", "aus", st)
        self.assertEqual(
            acts[0]["calls"],
            [("scene/turn_on", {"entity_id": "scene.ac_optimizer_takeover"})],
        )
        self.assertEqual(acts[0]["checks"], SNAP)
        self.assertTrue(st["snapshot"])  # kept until the restore is verified
        self.assertIn("zone_c", st["expected"])
        st = ex.apply_commit(st, acts[0]["on_verify"])
        self.assertIsNone(st["snapshot"])
        acts, st = transition("aus", "aus", st, now=NOW + timedelta(minutes=10))
        self.assertEqual(acts, [])

    def test_pauses_survive_mode_transitions(self):
        st = ex.default_state(NOW)
        st["last_mode"] = "versuch"
        st["paused"]["zone_c"] = ex.to_iso(NOW + timedelta(hours=3))
        for prev, mode in (("versuch", "schatten"), ("schatten", "versuch")):
            _, st = transition(prev, mode, st)
        self.assertIn("zone_c", st["paused"])
        _, st = transition(
            None, "versuch", ex.default_state(NOW) | {"paused": dict(st["paused"])}
        )
        self.assertIn("zone_c", st["paused"])

    def test_unverified_restore_retried_then_given_up(self):
        st = ex.default_state(NOW)
        _, st = transition(None, "versuch", st)
        acts, st = transition("versuch", "aus", st)
        self.assertEqual(len(acts), 1)
        on_fail = acts[0]["on_fail"]
        throttled, st = transition("aus", "aus", st, now=NOW + timedelta(minutes=1))
        self.assertEqual(throttled, [])
        for i in (1, 2):  # only read-backs that ran and failed count
            st = ex.apply_commit(st, on_fail)
            acts, st = transition("aus", "aus", st, now=NOW + timedelta(minutes=5 * i))
            self.assertEqual(acts[0]["kind"], "restore", i)
        st = ex.apply_commit(st, on_fail)
        acts, st = transition("aus", "aus", st, now=NOW + timedelta(minutes=30))
        self.assertEqual(acts, [])
        self.assertTrue(st["snapshot"]["restore_failed"])  # kept, never deleted

    def test_restore_falls_back_to_persisted_copy(self):
        st = ex.default_state(NOW)
        _, st = transition(None, "versuch", st)
        acts, _ = transition("versuch", "aus", st, scene_exists=False)
        self.assertEqual(
            acts[0]["calls"],
            [
                (
                    "scene/apply",
                    {
                        "entities": {
                            "climate.unit_a": {
                                "state": "heat",
                                "temperature": 21.0,
                                "fan_mode": "auto",
                            }
                        }
                    },
                )
            ],
        )

    def test_schatten_and_invalid_mode_do_nothing(self):
        st = ex.default_state(NOW)
        acts, st2 = transition("aus", "schatten", st)
        self.assertEqual(acts, [])
        acts, st3 = transition("schatten", None, st2)
        self.assertEqual(acts, [])
        self.assertEqual(st3["last_mode"], "schatten")


class PersistenceTest(unittest.TestCase):
    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            st = ex.default_state(NOW)
            st["paused"]["zone_c"] = ex.to_iso(NOW + timedelta(hours=4))
            st["snapshot"] = {"created_at": ex.to_iso(NOW), "states": SNAP}
            st["last_valid_plan_at"] = ex.to_iso(NOW)
            ex.save_state(path, st)
            loaded, note = ex.load_state(path, NOW + timedelta(days=1))
            self.assertIsNone(note)
            self.assertEqual(loaded, st)
            self.assertEqual(os.listdir(d), ["state.json"])  # no temp leftovers

    def test_missing_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            st, note = ex.load_state(path, NOW)
            self.assertIsNone(note)
            self.assertEqual(st["started_at"], ex.to_iso(NOW))
            Path(path).write_text("{broken")
            st, note = ex.load_state(path, NOW)
            self.assertIn("unreadable", note)
            self.assertTrue(os.path.exists(path + ".corrupt"))


class LimitsTest(unittest.TestCase):
    def test_limit_envelope_new_fields(self):
        for values in ((4.99, 19.99), (60.01, 21.01), (True, float("nan"))):
            with self.subTest(values=values):
                lim, errors = ex.limits_from_args(
                    dict(zip(("regulator_step_min", "emergency_low_night"), values))
                )
                self.assertEqual(len(errors), 2)
                self.assertEqual(
                    (lim.regulator_step_min, lim.emergency_low_night), (5, 20)
                )
        lim, errors = ex.limits_from_args(
            {"regulator_step_min": 60, "emergency_low_night": 21}
        )
        self.assertEqual(errors, [])
        self.assertEqual((lim.regulator_step_min, lim.emergency_low_night), (60, 21))

    def test_args_may_only_tighten(self):
        looser = {
            "setpoint_min": 15.5,
            "setpoint_max": 30.5,
            "off_min_room_temp": 18.5,
            "emergency_low": 18.5,
            "emergency_high": 24.0,
            "emergency_high_return_air": 26.0,
            "rate_limit_min": 10,
            "stale_plan_min": 60,
            "override_pause_hours": 2,
            "sensor_max_age_min": 45,
            "max_plan_validity_min": 180,
            "max_clock_skew_min": 5,
            "exclusion_hours": 1,
        }
        for name, value in looser.items():
            lim, errors = ex.limits_from_args({name: value})
            self.assertEqual(lim, ex.Limits(), name)
            self.assertEqual(len(errors), 1, name)
        tighter = {"setpoint_max": 23.5, "rate_limit_min": "20", "stale_plan_min": 30}
        lim, errors = ex.limits_from_args(tighter)
        self.assertEqual((lim.setpoint_max, lim.rate_limit_min), (23.5, 20.0))
        self.assertEqual(lim.stale_plan_min, 30.0)
        self.assertEqual(errors, [])
        lim, errors = ex.limits_from_args(
            {"emergency_low": 22.0, "emergency_high": 22.5}
        )
        self.assertEqual(lim, ex.Limits(emergency_low=22.0, emergency_high=22.5))
        lim, errors = ex.limits_from_args({"setpoint_min": 23.5, "setpoint_max": 23.5})
        self.assertEqual(lim, ex.Limits())
        self.assertTrue(errors)


# --------------------------------------------------------------------------
# AppDaemon adapter
# --------------------------------------------------------------------------


class AppTest(unittest.TestCase):
    def test_device_limits_prevent_partial_dispatch_and_invalid_restore(self):
        app = self.make_app()
        entity = "climate.unit_a"
        attrs = self.states[entity]["attributes"]
        attrs.update(min_temp=18, max_temp=26)
        self.assertEqual(ex.device_range(attrs, app.lim), (18, 26))
        for value in (17, 26.5, 22.25, float("nan")):
            action = {
                "kind": "emergency",
                "calls": ex.build_calls(
                    entity, {"hvac_mode": "off"}, ex._target("heat", value, "20%")
                ),
            }
            self.assertFalse(app._execute(action, "versuch", self.now))
            self.assertEqual(app.calls, [])
        for target in (
            {entity: {"temperature": 27}},
            {"climate.retired": {"state": "off"}},
        ):
            self.assertFalse(
                app._execute(
                    {
                        "kind": "restore",
                        "calls": [("scene/apply", {"entities": target})],
                    },
                    "aus",
                    self.now,
                )
            )
        self.assertEqual(app.calls, [])
        for step in (1, 0, False, None):
            with self.assertRaises(ValueError):
                ex.device_range({**attrs, "target_temp_step": step}, app.lim)
        del attrs["target_temp_step"]
        with self.assertRaises(ValueError):
            ex.device_range(attrs, app.lim)
        self.assertEqual(ex.device_range(attrs, app.lim, 0.5), (18, 26))

    def test_heads_require_explicit_valid_unique_climates(self):
        invalid = (
            None,
            {},
            [],
            {"zone_c": {}},
            {"a": {"climate": "sensor.room_a"}},
            {"a": {"climate": "climate.Bad Room"}},
            {"a": {"climate": "climate.unit_a"}, "b": {"climate": "climate.unit_a"}},
            {"a": {"climate": "climate.unit_a"}, "b": {"climate": "climate."}},
        )
        for config in invalid:
            with self.subTest(config=config):
                self.args["heads"] = config
                app = self.make_app()
                self.assertEqual(app.heads, {})
                app.state["snapshot"] = {"states": SNAP}
                for mode in ("versuch", "aus"):
                    self.set_mode(app, mode)
                    app._on_timer(gen=app._gen)
                self.assertEqual(app.calls, [])
                attrs = app.set_states[-1][1]["attributes"]
                self.assertEqual(attrs["managed_climates"], {})
                self.assertEqual(attrs["climatiq_active_heads"], [])
        del self.args["heads"]
        self.assertEqual(self.make_app().heads, {})

    def test_config_has_no_implicit_room_specific_control(self):
        self.args["heads"] = {
            "zone_c": {"climate": "climate.unit_a", "sensor": "sensor.room_a"}
        }
        del self.args["quiet_hours"]
        app = self.make_app()
        self.assertIsNone(app.tv_head)
        self.assertFalse(app.heads["zone_c"]["strong_warm_anchor"])
        self.assertEqual(app.quiet_hours, (22, 7, "40%"))

    def test_generations_are_isolated_by_status_entity(self):
        first = self.resume_app()
        request = self.resume_request(first)
        old_gen = first._gen
        self.args = {
            **self.args,
            "status_entity": "sensor.optimizer_b",
            "state_file": os.path.join(self.tmp.name, "b.json"),
        }
        second = self.make_app()
        self.assertFalse(first._retired({"gen": old_gen}))
        self.assertFalse(second._retired({"gen": second._gen}))
        self.send_resume(first, request)
        self.assertTrue(first.climatiq_ack["accepted"])
        first.initialize()
        first.set_states.clear()
        self.send_resume(first, request, gen=old_gen)
        self.assertEqual(first.set_states, [])
        self.assertFalse(second._retired({"gen": second._gen}))

    def test_resume_accepts_any_explicit_sensor_id(self):
        self.args["heads"]["zone_c"]["comfort_sensor"] = "sensor.comfort_a"
        app = self.make_app()
        self.assertEqual(app.climatiq_units, {"sensor.comfort_a": "climate.unit_a"})
        self.assertTrue(
            any(
                entity == "sensor.comfort_a"
                and kw.get("attribute") == "climatiq_resume"
                for _, entity, kw in app.listeners
            )
        )

    def test_active_heads_and_utc_update_after_pause_and_exclusion_expiry(self):
        app = self.resume_app()
        app._publish("versuch", self.now)
        self.assertEqual(
            app.set_states[-1][1]["attributes"]["climatiq_active_heads"], []
        )
        app.state["paused"]["zone_c"] = iso(self.now - timedelta(seconds=1))
        app.state["excluded"]["zone_c"] = iso(self.now - timedelta(seconds=1))
        before = copy.deepcopy(app.state)
        app._publish("versuch", self.now)
        attrs = app.set_states[-1][1]["attributes"]
        self.assertEqual(attrs["climatiq_active_heads"], ["zone_c"])
        self.assertEqual(attrs["resume_ready_heads"], [])
        self.assertEqual(attrs["climatiq_updated_at"], ex.to_iso(self.now))
        self.assertTrue(attrs["plan_valid"])
        self.assertEqual(app.state, before)
        self.states[app.mode_entity] = ha_state("aus")
        app._publish("aus", self.now)
        self.assertEqual(
            app.set_states[-1][1]["attributes"]["climatiq_active_heads"], []
        )

    def test_resume_transaction_does_not_expire_or_change_other_heads(self):
        app = self.resume_app()
        app.state["paused"]["zone_d"] = iso(self.now - timedelta(seconds=1))
        before = copy.deepcopy(app.state)
        request = self.resume_request(app)
        with patch.object(ex, "save_state", wraps=ex.save_state) as save:
            self.send_resume(app, request)
        save.assert_called_once_with(app.state_file, app.state)
        del before["paused"]["zone_c"]
        self.assertEqual(app.state, before)
        self.assertEqual(app.calls, [])

    def test_same_instant_new_pause_has_distinct_until_even_after_release(self):
        state = ex.default_state(self.now)
        handled, _, state = ex.classify_change(
            "zone_c", climate_ha(), climate_ha(temp=24), state, self.now, LIM
        )
        self.assertTrue(handled)
        first_until = state["paused"]["zone_c"]
        # A release/restart must retain the watermark for the next override.
        del state["paused"]["zone_c"]
        ex.save_state(self.args["state_file"], state)
        state, _ = ex.load_state(self.args["state_file"], self.now)
        _, _, state = ex.classify_change(
            "zone_c", climate_ha(), climate_ha(temp=23), state, self.now, LIM
        )
        second_until = state["paused"]["zone_c"]
        self.assertGreater(ex.parse_ts(second_until), ex.parse_ts(first_until))
        app = self.resume_app()
        request = self.resume_request(app, until=first_until)
        app.state["paused"]["zone_c"] = second_until
        self.send_resume(app, request)
        self.assertFalse(app.climatiq_ack["accepted"])
        self.assertEqual(app.state["paused"]["zone_c"], second_until)

    def resume_app(self):
        self.args["heads"] = copy.deepcopy(HEADS)
        self.args["heads"]["zone_c"]["comfort_sensor"] = "sensor.climatiq_eg"
        app = self.make_app()
        self.states[app.mode_entity] = ha_state("versuch")
        app._refresh_plan(self.now)
        app.state["paused"] = {
            "zone_c": iso(self.now + timedelta(hours=4)),
            "zone_d": iso(self.now + timedelta(hours=2)),
        }
        return app

    def resume_request(self, app, **changes):
        return {
            "id": "a" * 32,
            "climate": "climate.unit_a",
            "until": app.state["paused"]["zone_c"],
            "expires": iso(self.now + timedelta(seconds=10)),
            "status": app.status_entity,
            **changes,
        }

    def send_resume(self, app, request, **kwargs):
        self.states["sensor.climatiq_eg"] = ha_state("ok", {"climatiq_resume": request})
        app._on_resume(
            "sensor.climatiq_eg",
            "climatiq_resume",
            None,
            request,
            gen=kwargs.get("gen", app._gen),
        )

    def test_resume_success_persists_only_matching_pause_without_commands(self):
        app = self.resume_app()
        app._publish("versuch", self.now)
        attrs = app.set_states[-1][1]["attributes"]
        self.assertEqual(attrs["resume_ready_heads"], ["zone_c"])
        self.assertEqual(
            attrs["climatiq_units"], {"sensor.climatiq_eg": "climate.unit_a"}
        )
        self.assertEqual(
            attrs["managed_climates"], {h: c["climate"] for h, c in HEADS.items()}
        )
        listener = next(x for x in app.listeners if x[1] == "sensor.climatiq_eg")
        self.assertEqual(listener[2]["attribute"], "climatiq_resume")
        request = self.resume_request(app)
        self.send_resume(app, request)
        self.assertEqual(list(app.state["paused"]), ["zone_d"])
        self.assertEqual(
            json.loads(Path(app.state_file).read_text())["paused"], app.state["paused"]
        )
        self.assertEqual(app.climatiq_ack, {"id": request["id"], "accepted": True})
        self.assertEqual(app.calls, [])
        self.send_resume(app, request)
        self.assertFalse(app.climatiq_ack["accepted"])

    def test_resume_rejects_bad_requests(self):
        for changes in (
            {"climate": "climate.unit_c"},
            {"status": "sensor.other"},
            {"until": iso(self.now)},
            {"expires": iso(self.now)},
            {"expires": iso(self.now + timedelta(seconds=11))},
            {"expires": "invalid"},
        ):
            with self.subTest(changes=changes):
                app = self.resume_app()
                before = copy.deepcopy(app.state["paused"])
                self.send_resume(app, self.resume_request(app, **changes))
                self.assertEqual(app.state["paused"], before)
                self.assertFalse(app.climatiq_ack["accepted"])
                self.assertEqual(app.calls, [])

    def test_resume_guard_failures_hide_readiness(self):
        for guard in (
            "mode",
            "maintenance",
            "pending",
            "restore",
            "excluded",
            "dry_run",
            "shadow",
            "expired",
            "missing_head",
            "stale",
            "emergency",
        ):
            with self.subTest(guard=guard):
                app = self.resume_app()
                request = self.resume_request(app)
                if guard == "mode":
                    self.states[app.mode_entity] = ha_state("schatten")
                elif guard == "maintenance":
                    app.maintenance_enabled = True
                elif guard in ("pending", "restore"):
                    app.state["pending"][
                        "restore" if guard == "restore" else "head:zone_c"
                    ] = {}
                elif guard == "excluded":
                    app.state["excluded"]["zone_c"] = request["until"]
                elif guard == "dry_run":
                    app.regulator_heads = ["zone_c"]
                elif guard == "shadow":
                    app.plan["mode"] = "shadow"
                elif guard == "expired":
                    app.plan["valid_until"] = iso(self.now)
                elif guard == "missing_head":
                    del app.plan["heads"]["zone_c"]
                elif guard == "stale":
                    app.state["last_valid_plan_at"] = iso(
                        self.now - timedelta(minutes=45)
                    )
                elif guard == "emergency":
                    app.state["emergency"]["zone_c"] = {}
                self.send_resume(app, request)
                self.assertFalse(app.climatiq_ack["accepted"])
                self.assertIn("zone_c", app.state["paused"])
                self.assertEqual(
                    app.set_states[-1][1]["attributes"]["resume_ready_heads"], []
                )
                del app.state["paused"]["zone_c"]
                app._publish(self.states[app.mode_entity]["state"], self.now)
                self.assertEqual(
                    app.set_states[-1][1]["attributes"]["climatiq_active_heads"], []
                )

    def test_resume_write_failure_rolls_back_and_old_generation_is_inert(self):
        app = self.resume_app()
        request = self.resume_request(app)
        before = copy.deepcopy(app.state)
        with patch.object(ex, "save_state", side_effect=OSError("disk full")):
            self.send_resume(app, request)
        self.assertEqual(app.state, before)
        self.assertFalse(app.climatiq_ack["accepted"])
        app.set_states.clear()
        self.send_resume(app, request, gen=app._gen - 1)
        self.assertEqual(app.set_states, [])
        self.assertEqual(app.state, before)

    def test_resume_ambiguous_config_is_disabled(self):
        self.args["heads"] = copy.deepcopy(HEADS)
        for head in ("zone_c", "zone_d"):
            self.args["heads"][head]["comfort_sensor"] = "sensor.climatiq_duplicate"
        app = self.make_app()
        self.assertEqual(app.climatiq_units, {})
        self.assertFalse(
            any(kw.get("attribute") == "climatiq_resume" for _, _, kw in app.listeners)
        )

    def test_resume_stale_event_and_replaced_pause_are_rejected(self):
        for stale_sensor in (True, False):
            with self.subTest(stale_sensor=stale_sensor):
                app = self.resume_app()
                request = self.resume_request(app)
                self.states["sensor.climatiq_eg"] = ha_state(
                    "ok", {"climatiq_resume": request if not stale_sensor else None}
                )
                if not stale_sensor:
                    app.state["paused"]["zone_c"] = iso(self.now + timedelta(hours=5))
                app._on_resume(
                    "sensor.climatiq_eg", "climatiq_resume", None, request, gen=app._gen
                )
                self.assertFalse(app.climatiq_ack["accepted"])
                self.assertIn("zone_c", app.state["paused"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.args = {
            "heads": copy.deepcopy(HEADS),
            "quiet_hours": {"start": 22, "end": 7, "max_fan": "40%"},
            "plan_url": "https://planner.example/plan.json",
            "plan_hmac_key": KEY.hex(),
            "state_file": os.path.join(d, "state.json"),
            "action_log": os.path.join(d, "actions.jsonl"),
        }
        self.states = {
            "input_select.ac_optimizer_modus": ha_state("aus"),
            "sensor.room_a": ha_state("22.4"),
            "sensor.room_b": ha_state("22.1"),
            "sensor.room_c": ha_state("22.2"),
        }
        for cfg in HEADS.values():
            self.states[cfg["climate"]] = climate_ha()
        self.plan = make_plan(heads={"zone_c": HEAT40, "zone_d": OFF})
        self.now = NOW

    def make_app(self):
        app = ex.AcOptimizerExecutor(self.args, self.states)
        app._now = lambda: self.now
        app._fetch_raw = lambda: raw(self.plan)
        app.initialize()
        return app

    @staticmethod
    def fire_verify(app):
        pending = [t for t in app.timers if t[0] == "in"]
        app.timers = [t for t in app.timers if t[0] != "in"]
        for _, cb, _, kw in pending:
            cb(**kw)

    def set_mode(self, app, mode):
        self.states["input_select.ac_optimizer_modus"] = ha_state(mode)
        app._on_mode("input_select.ac_optimizer_modus", None, None, mode, gen=app._gen)

    def regulator_app(self, room=21.5, setpoint=22.0, fan="20%", **kwargs):
        self.args.update(
            {
                "regulator_heads": ["zone_c"],
                "regulator_dry_run": False,
                "fallback_fan": "20%",
                **kwargs,
            }
        )
        self.plan = make_plan(
            now=self.now,
            schema=2,
            heads={
                **{head: clim(fan="20%") for head in HEADS},
                "zone_c": {**ROOM_TARGET, "target_c": 22.0, "floor_c": 22.0},
            },
        )
        for cfg in HEADS.values():
            state = climate_ha(fan="20%")
            state["attributes"]["fan_modes"] = [
                "auto",
                "20%",
                "40%",
                "60%",
                "80%",
                "100%",
            ]
            self.states[cfg["climate"]] = state
        self.states["climate.unit_a"]["attributes"].update(
            temperature=setpoint, fan_mode=fan
        )
        self.room_reading(room)
        return self.make_app()

    def room_reading(self, value):
        self.states[HEADS["zone_c"]["sensor"]] = ha_state(str(value), updated=self.now)

    def regulator_plan(self, **fields):
        self.plan["heads"]["zone_c"].update(fields)
        self.plan["signature"] = ex.sign_plan(self.plan, KEY)

    def regulator_tick(self, app, minutes=0, room=None):
        self.now += timedelta(minutes=minutes)
        if room is not None:
            self.room_reading(room)
        self.states[app.mode_entity] = ha_state("versuch")
        app.calls.clear()
        _, cb, _, kw = app.timers[0]
        cb(**kw)
        return [
            (service, data)
            for service, data in app.calls
            if data.get("entity_id") == "climate.unit_a"
        ]

    def regulator_entries(self, kind="regulator"):
        with open(self.args["action_log"], encoding="utf-8") as journal:
            return [
                entry
                for line in journal
                if (entry := json.loads(line))["kind"] == kind
                and entry["head"] == "zone_c"
            ]

    def test_regulate_error_keeps_legacy_and_other_head_emergency(self):
        app = self.regulator_app()
        self.regulator_plan(temperature=24.0, fan_mode="20%")
        self.states[HEADS["zone_b"]["sensor"]] = ha_state("20.0")
        with patch.object(ex, "regulate", side_effect=RuntimeError("solver failed")):
            self.assertIn(
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 24.0},
                ),
                self.regulator_tick(app),
            )
        self.assertIn(
            (
                "climate/set_temperature",
                {
                    "entity_id": "climate.unit_b",
                    "temperature": LIM.fallback_low_temp,
                },
            ),
            app.calls,
        )
        errors = self.regulator_entries("regulator_error")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["error"], "RuntimeError: solver failed")

    def test_room_input_errors_keep_control_and_are_logged_hourly_per_head(self):
        app = self.regulator_app(
            room=20.0,
            regulator_dry_run=True,
            regulator_heads=["zone_c", "zone_b"],
        )
        self.plan["heads"]["zone_b"] = {**ROOM_TARGET, **HEAT40}
        with patch.object(app, "_room_input", side_effect=TypeError("bad room input")):
            for minutes in (0, 5, 54, 1):
                self.plan = make_plan(
                    now=self.now + timedelta(minutes=minutes),
                    schema=2,
                    heads=self.plan["heads"],
                )
                calls = self.regulator_tick(app, minutes, room=20.0)
                if minutes == 0:
                    self.assertIn(
                        (
                            "climate/set_temperature",
                            {
                                "entity_id": "climate.unit_a",
                                "temperature": LIM.fallback_low_temp,
                            },
                        ),
                        calls,
                    )
                    self.assertIn(
                        (
                            "climate/set_fan_mode",
                            {"entity_id": "climate.unit_b", "fan_mode": "40%"},
                        ),
                        app.calls,
                    )
        expected = {
            (head, t)
            for head in ("zone_c", "zone_b")
            for t in (NOW, NOW + timedelta(hours=1))
        }
        with open(self.args["action_log"], encoding="utf-8") as journal:
            errors = [
                (entry["head"], ex.parse_ts(entry["ts"]))
                for line in journal
                if (entry := json.loads(line))["kind"] == "regulator_error"
            ]
        self.assertCountEqual(errors, expected)
        logged = [
            json.loads(msg) for _, msg in app.logs if '"kind": "regulator_error"' in msg
        ]
        self.assertCountEqual(
            [(e["head"], ex.parse_ts(e["ts"])) for e in logged], expected
        )

    def regulator_event(self, app, room, seconds=0, head="zone_c"):
        self.now += timedelta(seconds=seconds)
        entity = HEADS[head]["sensor"]
        cb, _, kw = next(entry for entry in app.listeners if entry[1] == entity)
        old = self.states[entity]["state"]
        self.states[entity] = ha_state(str(room), updated=self.now)
        app.calls.clear()
        cb(entity, "state", old, str(room), **kw)
        return app.calls

    def test_dry_run_never_calls_services(self):
        app = self.regulator_app(regulator_dry_run=True)
        self.regulator_plan(temperature=22.0, fan_mode="20%")
        self.assertEqual(self.regulator_tick(app), [])
        entry = self.regulator_entries()[-1]
        self.assertTrue(entry["dry_run"])
        self.assertEqual(
            entry["decision"],
            {
                "hvac": "heat",
                "setpoint_c": 22.0,
                "fan_level": 1,
                "reason": "confirm_step",
            },
        )
        self.assertEqual(entry["predicted_c"], 21.5)
        self.assertEqual(entry["target"]["target_c"], 22.0)
        self.assertIn(("DEBUG", json.dumps(entry, ensure_ascii=False)), app.logs)
        self.assertFalse(
            any(d["kind"] == "regulator" for d in app.state["last_actions"])
        )

        self.assertFalse(
            any(
                d["kind"] == "regulator"
                for d in app.set_states[-1][1]["attributes"]["last_actions"]
            )
        )
        self.assertEqual(
            (
                entry["current_setpoint_c"],
                entry["current_fan_level"],
                entry["room_temp_c"],
            ),
            (22.0, 1, 21.5),
        )
        self.regulator_plan(temperature=24.0, fan_mode="60%")
        self.assertEqual(
            [
                data["temperature"]
                for service, data in self.regulator_tick(app)
                if service == "climate/set_temperature"
            ],
            [24.0],
        )

    def test_regulator_eval_logs_transitions_and_throttles_each_reason(self):
        app = self.regulator_app(regulator_dry_run=True)
        self.regulator_plan()
        self.regulator_tick(app)
        first = self.regulator_entries("regulator_eval")[-1]
        self.assertEqual(
            {name: value for name, value in first.items() if name != "ts"},
            {
                "kind": "regulator_eval",
                "head": "zone_c",
                "reason": "confirm_step",
                "raw_temp": 21.5,
                "median": 21.5,
                "slope_k_per_h": 0.0,
                "predicted": 21.5,
                "setpoint": 22.0,
                "hold": 22.0,
            },
        )
        self.regulator_tick(app, 5)
        app._room_samples.clear()
        self.regulator_tick(app, 1, room=22.0)
        app._room_samples.clear()
        self.regulator_tick(app, 1, room=21.5)
        self.regulator_tick(app, 8, room=21.5)
        entries = self.regulator_entries("regulator_eval")
        self.assertEqual(
            [entry["reason"] for entry in entries],
            ["confirm_step", "hold", "confirm_step"],
        )
        self.assertEqual(
            ex.parse_ts(entries[-1]["ts"]) - ex.parse_ts(first["ts"]),
            timedelta(minutes=15),
        )
        compact = [
            msg
            for level, msg in app.logs
            if level == "INFO" and '"kind":"regulator_eval"' in msg
        ]
        self.assertEqual([json.loads(msg) for msg in compact], entries)

    def test_live_regulator_step_and_rate_limit(self):
        app = self.regulator_app(room=21.7)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(
            [service for service, _ in self.regulator_tick(app, 5)],
            ["climate/set_temperature"],
        )
        self.assertEqual(
            self.states["climate.unit_a"]["attributes"]["temperature"], 22.5
        )
        self.assertEqual(self.regulator_tick(app, 4), [])
        self.assertEqual(self.regulator_tick(app, 1), [])
        self.assertEqual(self.regulator_tick(app, 14, room=21.7), [])
        self.assertEqual(
            self.regulator_tick(app, 1, room=21.7)[0][1]["temperature"], 23.0
        )

    def test_regulator_tuning_applies_valid_values_and_reports_invalid_values(self):
        app = self.regulator_app(
            room=21.75,
            regulator_tuning={
                "confirm_evals": 1,
                "deadband_k": True,
                "ki_k_per_kh": float("nan"),
                "kp": -1,
                "stagger_s": -1,
                "hold_band_k": 0.3,
            },
        )
        self.assertEqual(
            self.regulator_tick(app),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 22.5},
                )
            ],
        )
        for key in ("deadband_k", "ki_k_per_kh", "kp", "stagger_s"):
            with self.subTest(key=key):
                self.assertTrue(
                    any(
                        level == "ERROR" and f"regulator_tuning.{key}" in msg
                        for level, msg in app.logs
                    )
                )
        self.assertIn(
            ("WARNING", "unknown regulator_tuning.hold_band_k, ignored"), app.logs
        )
        self.assertFalse(
            any(level == "ERROR" and "hold_band_k" in msg for level, msg in app.logs)
        )

    def test_empty_regulator_tuning_uses_defaults_without_error(self):
        app = self.regulator_app(regulator_tuning=None)
        self.assertFalse(
            any(
                "regulator_tuning" in msg for level, msg in app.logs if level == "ERROR"
            )
        )

    def test_regulator_tuning_validates_cold_deadband(self):
        config, _, errors, _ = ex.regulator_tuning_from_args({"deadband_cold_k": 0.2})
        self.assertEqual((config.deadband_cold_k, errors), (0.2, []))
        config, _, errors, _ = ex.regulator_tuning_from_args({"deadband_cold_k": -0.1})
        self.assertEqual(config.deadband_cold_k, 0.1)
        self.assertIn("regulator_tuning.deadband_cold_k", errors[0])

    def test_regulator_tuning_applies_pi_gains(self):
        config, _, errors, warnings = ex.regulator_tuning_from_args(
            {
                "kp": 0.8,
                "ki_k_per_kh": 0.4,
                "comfort_margin_k": 0.3,
                "dead_time_min": 20,
                "cold_step_wait_min": 18,
                "strong_persist_min": 12,
            }
        )
        self.assertEqual((config.kp, config.ki_k_per_kh, errors), (0.8, 0.4, []))
        self.assertEqual((config.comfort_margin_k, config.dead_time_min), (0.3, 20))
        self.assertEqual(
            (config.cold_step_wait_min, config.strong_persist_min), (18, 12)
        )
        self.assertEqual(warnings, [])

    def test_stagger_sends_cold_step_first_and_defers_other_head_until_due(self):
        office = HEADS["zone_b"]["sensor"]
        app = self.regulator_app(
            room=21.75,
            setpoint_step=1.0,
            regulator_heads=["zone_c", "zone_b"],
        )
        self.plan["heads"]["zone_b"] = {**ROOM_TARGET, "target_c": 22.0}
        self.regulator_plan()
        self.states[office] = ha_state("23.2", updated=self.now)
        self.regulator_tick(app)
        self.assertFalse(
            any(service.startswith("climate/") for service, _ in app.calls)
        )
        self.regulator_tick(app, 5)
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 23.0},
                )
            ],
        )
        self.assertNotIn("zone_b", app.state["expected"])
        self.assertNotIn("zone_b", app.state["last_change"])
        with open(self.args["action_log"], encoding="utf-8") as journal:
            deferred = [
                entry
                for line in journal
                if (entry := json.loads(line)).get("reason") == "stagger"
            ]
        self.assertEqual(
            [(e["head"], e["kind"]) for e in deferred],
            [("zone_b", "rate_limited")],
        )
        self.assertFalse(
            any(e.get("reason") == "stagger" for e in app.state["last_actions"])
        )

        self.assertEqual(self.regulator_event(app, 23.2, seconds=30, head="zone_b"), [])
        _, callback, delay, kwargs = next(
            timer for timer in app.timers if timer[1].__name__ == "_on_stagger_retry"
        )
        self.assertEqual(delay, 60)
        self.now += timedelta(seconds=30)
        callback(**kwargs)
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_b", "temperature": 21.0},
                )
            ],
        )

    def test_cold_step_can_take_slot_after_non_cold_sensor_event(self):
        app = self.regulator_app(
            room=21.9,
            setpoint_step=1.0,
            regulator_heads=["zone_c", "zone_b"],
            regulator_tuning={"confirm_evals": 1},
        )
        self.plan["heads"]["zone_b"] = ROOM_TARGET.copy()
        self.regulator_plan()
        self.states[HEADS["zone_b"]["sensor"]] = ha_state("22.6", updated=self.now)
        self.regulator_tick(app)
        self.assertEqual(
            self.regulator_event(app, 23.2, seconds=270, head="zone_b"),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_b", "temperature": 21.0},
                )
            ],
        )
        self.assertEqual(
            self.regulator_tick(app, 0.5, room=21.8),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 23.0},
                )
            ],
        )

    def test_stagger_clamps_timestamp_from_before_backward_clock_jump(self):
        app = self.regulator_app(room=23.2, regulator_tuning={"confirm_evals": 1})
        app.state["regulator_stagger_at"] = ex.to_iso(self.now + timedelta(hours=1))
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(app.state["regulator_stagger_at"], ex.to_iso(self.now))
        _, callback, delay, kwargs = next(
            timer for timer in app.timers if timer[1].__name__ == "_on_stagger_retry"
        )
        self.assertEqual(delay, 60)
        self.now += timedelta(seconds=delay)
        app.calls.clear()
        callback(**kwargs)
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 21.5},
                )
            ],
        )

    def test_budget_is_preserved_through_stagger_and_cleared_on_send(self):
        app = self.regulator_app(
            room=22.85,
            setpoint=24,
            setpoint_step=1.0,
            outdoor_sensor="sensor.outdoor",
            regulator_tuning={"confirm_evals": 1},
        )
        self.states["sensor.outdoor"] = ha_state("8")
        head = "zone_c"
        app.state["room_regulator"][head] = {
            "hold_offset": {"5.0": 1.76},
            "overshoot_km": 35.0,
            "settled_room_c": {"5.0": {"23.0": 22.55}},
        }
        app.state["regulator_stagger_at"] = iso(self.now)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(app.state["room_regulator"][head]["overshoot_km"], 35.0)
        self.assertEqual(
            self.regulator_tick(app, 1),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 23.0},
                )
            ],
        )
        self.assertEqual(app.state["room_regulator"][head]["overshoot_km"], 0.0)

    def test_cold_step_journal_preserves_reason_for_starting_heat(self):
        app = self.regulator_app(room=21.75, regulator_tuning={"confirm_evals": 1})
        self.states["climate.unit_a"]["state"] = "off"
        self.regulator_tick(app)
        entry = self.regulator_entries("regulator_command")[-1]
        self.assertEqual(
            (entry["reason"], entry["cold_reason"]), ("on_below_target", "cold_step")
        )

    def test_cold_unwind_preserves_episode_until_setpoint_is_sent(self):
        app = self.regulator_app(room=21.7, setpoint=25, setpoint_step=1.0)
        self.regulator_plan(target_c=21.5, floor_c=21.5)
        head = "zone_c"
        app._room_samples[head] = [(self.now - timedelta(minutes=5), 21.5)]
        app.state["room_regulator"][head] = {
            "cold_base_setpoint_c": 23,
            "last_step_at": iso(self.now - timedelta(minutes=5)),
        }
        app.state["regulator_stagger_at"] = iso(self.now)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(app.state["room_regulator"][head]["cold_base_setpoint_c"], 23)
        self.assertEqual(
            self.regulator_tick(app, 1, room=21.73),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 24},
                )
            ],
        )
        self.assertTrue(app.state["room_regulator"][head]["cold_unwinding"])
        self.assertEqual(
            self.regulator_tick(app, 5, room=21.85),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 23},
                )
            ],
        )
        self.assertIsNone(app.state["room_regulator"][head]["cold_base_setpoint_c"])

    def test_stagger_prioritizes_boost_then_strong_down_over_normal_step(self):
        app = self.regulator_app(
            room=23.5,
            setpoint_step=1.0,
            regulator_heads=["zone_c", "zone_b", "zone_d"],
            regulator_tuning={"stagger_s": 90},
        )
        office, child = (HEADS[head]["sensor"] for head in ("zone_b", "zone_d"))
        self.plan["heads"]["zone_b"] = {**ROOM_TARGET, "floor_c": 22.0}
        self.plan["heads"]["zone_d"] = ROOM_TARGET.copy()
        self.regulator_plan()
        self.states[office] = ha_state("22.0", updated=self.now)
        self.states[child] = ha_state("22.0", updated=self.now)
        self.regulator_tick(app)
        app.state["room_regulator"]["zone_c"]["last_step_at"] = ex.to_iso(self.now)
        self.states[child] = ha_state("23.4", updated=self.now + timedelta(minutes=5))
        self.regulator_tick(app, 5, room=23.5)

        self.states[office] = ha_state("21.25", updated=self.now + timedelta(minutes=5))
        self.regulator_tick(app, 5, room=23.75)
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_b", "fan_mode": "40%"},
                )
            ],
        )
        self.assertIsNone(app.state["room_regulator"]["zone_c"]["strong_at"])
        self.assertEqual(self.regulator_event(app, 23.75, seconds=60), [])
        self.regulator_tick(app, 0.5)
        # Sustained warmth still takes priority, with the reduction sized from the average.
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 21.0},
                )
            ],
        )
        self.assertEqual(
            app.state["room_regulator"]["zone_c"]["strong_at"], ex.to_iso(self.now)
        )
        self.assertEqual(self.regulator_event(app, 21.75, seconds=60), [])
        self.regulator_tick(app, 0.5)
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_c", "temperature": 21.0},
                )
            ],
        )

    def test_stagger_breaks_priority_ties_by_largest_absolute_error(self):
        app = self.regulator_app(
            room=23.25,
            setpoint_step=1.0,
            regulator_heads=["zone_c", "zone_b"],
        )
        self.plan["heads"]["zone_b"] = ROOM_TARGET.copy()
        self.regulator_plan()
        self.states[HEADS["zone_b"]["sensor"]] = ha_state("22.75", updated=self.now)
        self.regulator_tick(app)
        self.regulator_tick(app, 5)
        self.assertEqual(
            app.calls,
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 21.0},
                )
            ],
        )

    def test_stagger_splits_setpoint_and_fan_without_starting_deferred_boost(self):
        app = self.regulator_app(
            room=21.25, setpoint=25.5, regulator_tuning={"confirm_evals": 1}
        )
        self.assertEqual(
            self.regulator_tick(app),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 26.0},
                )
            ],
        )
        self.assertIsNone(app.state["room_regulator"]["zone_c"]["boost_since"])
        self.assertNotIn("fan_mode", app.state["expected"]["zone_c"])
        self.assertEqual(
            self.regulator_tick(app, 5),
            [
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_a", "fan_mode": "40%"},
                )
            ],
        )
        self.assertEqual(
            app.state["room_regulator"]["zone_c"]["boost_since"],
            ex.to_iso(self.now),
        )

    def test_onoff_keeps_15min_limit(self):
        app = self.regulator_app()
        self.regulator_tick(app)
        self.regulator_tick(app, 5)
        self.states["climate.unit_a"]["state"] = "off"
        self.assertEqual(self.regulator_tick(app, 5), [])
        self.assertEqual(self.regulator_tick(app, 9), [])
        self.assertIn(
            (
                "climate/set_hvac_mode",
                {"entity_id": "climate.unit_a", "hvac_mode": "heat"},
            ),
            self.regulator_tick(app, 1),
        )

    def test_quiet_hours_cap_blocks_boost(self):
        self.now += timedelta(hours=4)
        for cap, expected in (("20%", 1), ("40%", 2)):
            with self.subTest(cap=cap):
                app = self.regulator_app(
                    room=21.25, quiet_hours={"start": 22, "end": 7, "max_fan": cap}
                )
                self.regulator_tick(app)
                self.assertEqual(
                    self.regulator_entries()[-1]["decision"]["fan_level"], expected
                )
                self.assertEqual(
                    self.states["climate.unit_a"]["attributes"]["fan_mode"], cap
                )
                for key in ("state_file", "action_log"):
                    Path(self.args[key]).unlink()

    def test_tv_cap_blocks_boost(self):
        app = self.regulator_app(room=21.25, tv_fan_entity="media_player.tv")
        self.states["media_player.tv"] = ha_state("playing")
        self.regulator_tick(app)
        self.fire_verify(app)
        self.assertFalse(any(data.get("fan_mode") == "40%" for _, data in app.calls))
        self.assertEqual(self.regulator_entries()[-1]["decision"]["fan_level"], 1)

    def test_cached_preheat_keeps_comfort_floor_until_baseline(self):
        app = self.regulator_app(room=22.3, setpoint=23)
        self.regulator_plan(target_c=22.5, floor_c=22.0)
        self.regulator_tick(app)
        self.assertEqual(self.regulator_entries()[-1]["target"]["floor_c"], 22.0)
        self.regulator_tick(app, 20, room=22.3)
        entry = self.regulator_entries()[-1]
        self.assertEqual(
            (entry["target"]["target_c"], entry["target"]["floor_c"]), (22.5, 22.0)
        )
        self.assertNotEqual(entry["decision"]["reason"], "cold_step")
        self.assertIn(
            (
                "climate/set_temperature",
                {"entity_id": "climate.unit_a", "temperature": 22.0},
            ),
            self.regulator_tick(app, 25, room=22.3),
        )

    def test_night_flag_uses_night_emergency_floor(self):
        app = self.regulator_app(room=20.25)
        self.regulator_plan(target_c=21.0, floor_c=21.0, night=True)
        self.regulator_tick(app)
        self.assertEqual(self.states["climate.unit_a"]["attributes"]["fan_mode"], "40%")
        self.assertFalse(app.state["emergency"])
        self.regulator_tick(app, 45, room=20.25)
        self.assertEqual(app.state["emergency"]["zone_c"]["direction"], "heat")

    def test_night_floor_applies_while_legacy_command_is_off(self):
        app = self.regulator_app(room=20.25, regulator_dry_run=True)
        self.regulator_plan(
            target_c=20.5, floor_c=20.5, night=True, legacy_hvac_mode="off"
        )
        self.assertEqual(self.regulator_tick(app), [])
        self.assertFalse(app.state["emergency"])
        self.assertEqual(self.regulator_entries()[-1]["target"]["target_c"], 20.5)

    def test_live_regulator_can_heat_when_legacy_command_is_off(self):
        app = self.regulator_app(room=21.5)
        self.states["climate.unit_a"]["state"] = "off"
        self.regulator_plan(legacy_hvac_mode="off")
        self.assertIn(
            (
                "climate/set_hvac_mode",
                {"entity_id": "climate.unit_a", "hvac_mode": "heat"},
            ),
            self.regulator_tick(app),
        )
        self.assertEqual(self.regulator_entries()[-1]["decision"]["hvac"], "heat")

    def test_held_night_target_keeps_night_floor_until_baseline(self):
        app = self.regulator_app(room=20.6, setpoint=20.5)
        self.regulator_plan(target_c=20.5, floor_c=20.0, night=True)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(self.regulator_tick(app, 20, room=20.6), [])
        self.assertFalse(app.state["emergency"])
        entry = self.regulator_entries()[-1]
        target = entry["target"]
        self.assertEqual(
            (target["target_c"], target["floor_c"], target["night"]), (20.5, 20.0, True)
        )
        self.assertEqual(
            self.regulator_tick(app, 25, room=21.1),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 22.0},
                )
            ],
        )

    def test_off_regulated_head_with_stale_sensor_heats_to_baseline(self):
        app = self.regulator_app(setpoint=23.0, fan="40%", sensor_max_age_min=5)
        self.states["climate.unit_a"]["state"] = "off"
        self.regulator_plan(temperature=24.0, fan_mode="60%")
        self.assertEqual(
            self.regulator_tick(app, 6),
            [
                (
                    "climate/set_hvac_mode",
                    {"entity_id": "climate.unit_a", "hvac_mode": "heat"},
                ),
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 22.0},
                ),
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_a", "fan_mode": "20%"},
                ),
            ],
        )

    def test_brief_sensor_outage_uses_last_valid_report(self):
        app = self.regulator_app(room=22.0, fan="20%")
        entity = HEADS["zone_c"]["sensor"]
        self.states["climate.unit_a"]["state"] = "off"
        self.states[entity] = ha_state("22.0", updated=self.now - timedelta(seconds=30))
        self.regulator_plan(target_c=20.5, floor_c=20.0)
        self.assertEqual(self.regulator_tick(app), [])
        self.states[entity] = ha_state("unavailable", updated=self.now)
        self.assertEqual(self.regulator_tick(app, 0.5), [])
        self.assertEqual(self.regulator_tick(self.make_app()), [])

    def test_constant_room_sensor_stays_fresh_for_45_minutes(self):
        app = self.regulator_app(room=22.0, fan="20%")
        entity = HEADS["zone_c"]["sensor"]
        self.states["climate.unit_a"]["state"] = "off"
        self.plan["valid_until"] = iso(self.now + timedelta(hours=1))
        self.regulator_plan(target_c=20.5, floor_c=20.0)

        def live_state(template, **kwargs):
            self.assertIn(entity, template)
            payload = {entity: {**self.states[entity], "last_reported": iso(self.now)}}
            return payload if self.now.minute % 10 == 0 else json.dumps(payload)

        with patch.object(app, "render_template", side_effect=live_state) as read:
            for step in (0, *([5] * 9)):
                self.assertEqual(self.regulator_tick(app, step), [])
            self.assertEqual(read.call_count, 10)
        self.assertEqual(self.states["climate.unit_a"]["state"], "off")
        self.assertEqual(self.regulator_entries("off_refused"), [])

    def test_room_sensor_without_reported_timestamp_uses_available_update(self):
        app = self.regulator_app(room=22.0, fan="20%")
        entity = HEADS["zone_c"]["sensor"]
        self.states["climate.unit_a"]["state"] = "off"
        self.regulator_plan(target_c=20.5, floor_c=20.0)
        del self.states[entity]["last_reported"]
        self.assertEqual(self.regulator_tick(app), [])

        app.state["room_sensor_reports"].clear()
        del self.states[entity]["last_updated"]
        self.assertEqual(self.regulator_tick(app, 1), [])

    def assert_room_report_fallback(self, response=None, error=None, partial=False):
        app = self.regulator_app(room=22.0, fan="20%")
        entity = HEADS["zone_c"]["sensor"]
        self.states["climate.unit_a"]["state"] = "off"
        self.plan["valid_until"] = iso(self.now + timedelta(hours=1))
        self.regulator_plan(target_c=20.5, floor_c=20.0)
        complete = {
            cfg["sensor"]: self.states[cfg["sensor"]]
            for cfg in HEADS.values()
            if cfg["sensor"]
        }
        with patch.object(app, "render_template", return_value=complete):
            self.assertEqual(self.regulator_tick(app), [])

        if partial:
            response = {key: value for key, value in complete.items() if key != entity}
        with patch.object(
            app, "render_template", return_value=response, side_effect=error
        ):
            # The subscription has a usable report one minute later than the batch.
            report_time = self.now + timedelta(minutes=1)
            self.states[entity] = ha_state("21.9", updated=report_time)
            self.assertEqual(self.regulator_tick(app, 1), [])
            status = app.set_states[-1][1]["attributes"]["room_report_error"]
            self.assertIn(entity, status)
            if partial:
                self.assertNotIn(HEADS["zone_b"]["sensor"], status)
            self.assertEqual(app.state["room_sensor_reports"][entity]["value"], 21.9)
            expected_stamp = ex.to_iso(report_time)
            self.assertEqual(
                app.state["room_sensor_reports"][entity]["last_reported"],
                expected_stamp,
            )

            self.states[entity] = ha_state(
                "unavailable", updated=self.now + timedelta(minutes=1)
            )
            self.assertEqual(self.regulator_tick(app, 1), [])
            self.assertEqual(
                app.state["room_sensor_reports"][entity]["last_reported"],
                expected_stamp,
            )
            self.assertIn(
                (
                    "climate/set_hvac_mode",
                    {"entity_id": "climate.unit_a", "hvac_mode": "heat"},
                ),
                self.regulator_tick(app, 30),
            )
            self.assertEqual(
                app.state["room_sensor_reports"][entity]["last_reported"],
                expected_stamp,
            )

        complete[entity] = ha_state("22.0", updated=self.now)
        with patch.object(app, "render_template", return_value=complete):
            self.regulator_tick(app)
            self.regulator_tick(app, 1)
        self.assertIsNone(app.set_states[-1][1]["attributes"]["room_report_error"])
        report_logs = [
            level for level, msg in app.logs if msg.startswith("live room reports")
        ]
        self.assertEqual(report_logs, ["WARNING", "INFO"])

    def test_room_report_fallback_for_none(self):
        self.assert_room_report_fallback()

    def test_room_report_fallback_for_exception(self):
        self.assert_room_report_fallback(error=TimeoutError("HA unavailable"))

    def test_room_report_fallback_for_garbage_string(self):
        self.assert_room_report_fallback(response="garbage")

    def test_room_report_fallback_for_partial_dict(self):
        self.assert_room_report_fallback(partial=True)

    def test_invalid_sensor_id_is_logged_and_excluded_from_room_reports(self):
        bad = "sensor.Bad Room"
        self.args["heads"] = {
            **HEADS,
            "zone_b": {**HEADS["zone_b"], "sensor": bad},
        }
        app = self.make_app()
        with patch.object(app, "render_template", return_value={}) as render:
            app._on_timer(gen=app._gen)
        self.assertIsNone(app.heads["zone_b"]["sensor"])
        self.assertTrue(
            any("invalid sensor entity ID" in msg and bad in msg for _, msg in app.logs)
        )
        template = render.call_args.args[0]
        self.assertNotIn(bad, template)
        self.assertIn(HEADS["zone_c"]["sensor"], template)

    def test_failed_sensor_read_uses_last_valid_report(self):
        app = self.regulator_app(room=22.0, fan="20%")
        entity = HEADS["zone_c"]["sensor"]
        self.states["climate.unit_a"]["state"] = "off"
        self.regulator_plan(target_c=20.5, floor_c=20.0)
        self.assertEqual(self.regulator_tick(app), [])
        get_state = app.get_state

        def disconnected(sensor, *args, **kwargs):
            if sensor == entity:
                raise TimeoutError("HA unavailable")
            return get_state(sensor, *args, **kwargs)

        with patch.object(app, "get_state", side_effect=disconnected):
            self.assertEqual(self.regulator_tick(app, 0.5), [])
        self.assertIsNone(app.last_error)

    def assert_restores_off_after_sensor_fallback(
        self, in_set, fail_setpoint=False, quiet=False
    ):
        app = self.regulator_app(room=22.0, fan="20%", setpoint=21.0)
        head = "zone_c"
        entity = HEADS[head]["climate"]
        room_sensor = HEADS[head]["sensor"]
        self.states[entity]["state"] = "off"
        self.plan["block"]["arm"] = ex.SELECTION_ARM
        self.plan["valid_until"] = iso(self.now + timedelta(hours=1))
        self.regulator_plan(target_c=20.5, floor_c=20.0, in_set=in_set, quiet=quiet)
        self.assertEqual(self.regulator_tick(app), [])

        # All timestamps stay at the last observation until the sensor reports again.
        self.assertEqual(self.states[room_sensor]["last_updated"], ex.to_iso(self.now))
        if fail_setpoint:
            app.fail_services.add("climate/set_temperature")
        try:
            self.assertIn(
                ("climate/set_hvac_mode", {"entity_id": entity, "hvac_mode": "heat"}),
                self.regulator_tick(app, 35),
            )
        finally:
            app.fail_services.clear()
        self.fire_verify(app)
        fallback_climate = self.states[entity]
        self.assertEqual(self.regulator_tick(app, 1, room=20.3), [])
        self.assertIn(
            ("climate/set_hvac_mode", {"entity_id": entity, "hvac_mode": "off"}),
            self.regulator_tick(app, 1, room=22.0),
        )
        app._on_climate(
            entity,
            "all",
            fallback_climate,
            {**self.states[entity], "last_updated": iso(self.now)},
            head=head,
            gen=app._gen,
        )
        self.assertEqual(app.state["paused"], {})

    def test_fresh_room_restores_off_for_selected_head(self):
        self.assert_restores_off_after_sensor_fallback(in_set=True)

    def test_fresh_room_restores_off_for_unselected_head(self):
        self.assert_restores_off_after_sensor_fallback(in_set=False)

    def test_fresh_room_restores_off_for_quiet_unselected_head(self):
        self.assert_restores_off_after_sensor_fallback(in_set=False, quiet=True)

    def test_sensor_fallback_is_tracked_if_only_the_heat_command_succeeds(self):
        self.assert_restores_off_after_sensor_fallback(in_set=True, fail_setpoint=True)

    def test_live_regulator_owns_off_above_its_target(self):
        app = self.regulator_app(
            room=22.1, head_limits={"zone_c": {"off_min_room_temp": 22.5}}
        )
        self.states["climate.unit_a"]["state"] = "off"
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(self.regulator_entries()[-1]["decision"]["hvac"], "off")

    def test_live_sensor_event_steps_and_obeys_rate_limit(self):
        app = self.regulator_app(room=22.0)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(self.regulator_event(app, 21.75, seconds=120), [])
        self.assertEqual(
            [srv for srv, _ in self.regulator_event(app, 21.5, seconds=60)],
            ["climate/set_temperature"],
        )
        self.assertEqual(
            self.states["climate.unit_a"]["attributes"]["temperature"], 22.5
        )
        self.assertEqual(self.regulator_event(app, 21.5, seconds=60), [])
        self.assertEqual(self.regulator_event(app, 21.5, seconds=240), [])
        self.assertEqual(
            self.regulator_event(app, 21.5, seconds=900)[0][1]["temperature"], 23.0
        )

    def test_live_sensor_event_triggers_emergency_during_step_lockout(self):
        app = self.regulator_app(room=21.25, fallback_low_temp=23.0)
        self.regulator_tick(app)
        self.assertEqual(
            self.regulator_event(app, 20.5, seconds=30),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 23.0},
                ),
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_a", "fan_mode": "20%"},
                ),
            ],
        )
        self.assertEqual(self.regulator_entries("emergency")[-1]["head"], "zone_c")

    def test_sensor_event_waits_for_mode_transition_and_snapshot(self):
        app = self.regulator_app()
        app._on_timer(gen=app._gen)
        self.states[app.mode_entity] = ha_state("versuch")
        self.assertEqual(self.regulator_event(app, 21.5), [])
        self.set_mode(app, "versuch")
        self.assertEqual(app.calls[0][0], "scene/create")
        self.assertEqual(
            app.state["snapshot"]["states"]["climate.unit_a"]["temperature"], 22.0
        )

    def test_whole_degree_grid_regulates_live(self):
        app = self.regulator_app(room=21.7, setpoint_step=1.0)
        self.assertFalse(app.regulator_dry_run)
        self.assertEqual(app.lim.setpoint_step, 1.0)
        self.assertEqual(app.lim.fallback_low_temp, 23.0)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(
            self.regulator_tick(app, 5),
            [
                (
                    "climate/set_temperature",
                    {"entity_id": "climate.unit_a", "temperature": 23.0},
                )
            ],
        )
        self.assertFalse(self.regulator_entries()[-1]["dry_run"])
        self.assertTrue(
            any(level == "INFO" and "grid: 1 K" in msg for level, msg in app.logs)
        )

    def test_first_cycle_after_override_expiry_uses_current_reading(self):
        app = self.regulator_app(room=21.7)
        app.state["paused"]["zone_c"] = iso(NOW)
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(
            self.regulator_entries()[-1]["decision"]["reason"], "confirm_step"
        )
        self.assertEqual(self.regulator_tick(app, 5)[0][1]["temperature"], 22.5)

    def test_stale_outdoor_sensor_is_ignored(self):
        app = self.regulator_app(outdoor_sensor="sensor.outdoor", sensor_max_age_min=5)
        self.states["sensor.outdoor"] = ha_state(
            "-1", updated=NOW - timedelta(minutes=6)
        )
        with patch.object(ex, "regulate", wraps=ex.regulate) as regulate:
            self.regulator_tick(app)
        self.assertIsNone(regulate.call_args.args[2].outdoor_c)

    def test_invalid_regulator_head_lists_are_rejected(self):
        for configured in ("zone_c", ["zone_c", "unknown"], [{}]):
            with self.subTest(configured=configured):
                app = self.regulator_app(regulator_heads=configured)
                self.assertEqual(self.regulator_tick(app), [])
                self.assertFalse(
                    any(
                        entity == HEADS["zone_c"]["sensor"]
                        for _, entity, _ in app.listeners
                    )
                )
                self.assertTrue(
                    any(
                        "regulator_heads" in msg
                        for level, msg in app.logs
                        if level == "ERROR"
                    )
                )

    def test_regulator_head_without_room_sensor_is_excluded(self):
        app = self.regulator_app(regulator_heads=["zone_c", "zone_e"])
        self.plan = make_plan(
            schema=2, heads={**self.plan["heads"], "zone_e": ROOM_TARGET}
        )
        self.regulator_tick(app)
        self.assertNotIn("zone_e", app.regulator_heads)
        self.assertTrue(
            any(
                "zone_e" in msg and "sensor" in msg
                for level, msg in app.logs
                if level == "ERROR"
            )
        )

    def test_override_pause_blocks_regulator_and_learning(self):
        app = self.regulator_app(room=22.1, outdoor_sensor="sensor.outdoor")
        self.states["sensor.outdoor"] = ha_state("-1")
        head = "zone_c"
        self.assertEqual(self.regulator_tick(app), [])
        self.assertEqual(self.regulator_tick(app, 5, room=22.1), [])
        learned = app.state["room_regulator"][head]["hold_offset"]["-5.0"]
        integral_step = (
            (app.regulator_cfg.comfort_margin_k - 0.1)
            * app.regulator_cfg.ki_k_per_kh
            * 5
            / 60
        )
        self.assertAlmostEqual(learned, integral_step)

        app.state["paused"][head] = iso(self.now + timedelta(minutes=8))
        self.assertEqual(self.regulator_tick(app, 5, room=22.1), [])
        self.assertFalse(app.state["room_regulator"][head].get("last_integrated_at"))
        self.assertFalse(app.state["room_regulator"][head].get("last_overshoot_at"))
        self.assertEqual(self.regulator_tick(app, 5, room=22.1), [])
        self.assertEqual(
            app.state["room_regulator"][head]["hold_offset"]["-5.0"], learned
        )

        self.assertEqual(self.regulator_tick(app, 5, room=22.1), [])
        state, _ = ex.load_state(self.args["state_file"], self.now)
        self.assertAlmostEqual(
            state["room_regulator"][head]["hold_offset"]["-5.0"],
            learned + integral_step,
        )

    def test_setpoint_readback_mismatch_journaled(self):
        app = self.regulator_app(
            room=21.7, verify_delay_s=75, regulator_tuning={"confirm_evals": 1}
        )
        app.apply_calls = False
        self.assertEqual(self.regulator_tick(app)[0][1]["temperature"], 22.5)
        self.assertEqual(self.regulator_event(app, 21.5, seconds=60), [])
        self.assertEqual(self.regulator_entries("regulator_readback_mismatch"), [])
        self.now += timedelta(seconds=15)
        self.assertEqual(self.regulator_tick(app), [])
        entry = self.regulator_entries("regulator_readback_mismatch")[-1]
        self.assertEqual((entry["commanded_c"], entry["reported_c"]), (22.5, 22.0))
        self.assertEqual(self.regulator_tick(app, 1), [])
        self.assertEqual(len(self.regulator_entries("regulator_readback_mismatch")), 1)

    def test_rounded_readback_stays_live_and_is_logged_hourly(self):
        app = self.regulator_app(room=21.7, regulator_tuning={"confirm_evals": 1})
        head = "zone_c"
        entity = HEADS[head]["climate"]
        callback, _, kwargs = next(
            entry for entry in app.listeners if entry[1] == entity
        )
        kwargs = {key: value for key, value in kwargs.items() if key != "attribute"}

        def reported_setpoint(value, user_id=None):
            old = self.states[entity]
            new = copy.deepcopy(old)
            new["attributes"]["temperature"] = value
            new["context"]["user_id"] = user_id
            new["last_updated"] = ex.to_iso(self.now)
            self.states[entity] = new
            callback(entity, "all", old, new, **kwargs)

        self.assertEqual(self.regulator_tick(app)[0][1]["temperature"], 22.5)
        # HA reports the commanded value initially. The KNX sync corrects it later.
        self.assertEqual(self.regulator_event(app, 21.7, seconds=75), [])
        self.assertEqual(self.regulator_entries("regulator_readback_mismatch"), [])
        self.now = NOW + timedelta(hours=1)
        reported_setpoint(23.0)
        self.assertNotIn(head, app.state["paused"])
        for minutes, command in ((10, 23.5), (50, 24.5)):
            self.plan = make_plan(
                now=self.now + timedelta(minutes=minutes - 5),
                schema=2,
                heads=self.plan["heads"],
            )
            # A follow-up cold step needs two fresh readings to establish the trend.
            self.assertFalse(
                any(
                    service == "climate/set_temperature"
                    for service, _ in self.regulator_tick(app, minutes - 5, room=21.4)
                )
            )
            self.assertEqual(
                [
                    data["temperature"]
                    for service, data in self.regulator_tick(app, 5, room=21.4)
                    if service == "climate/set_temperature"
                ],
                [command],
            )
            reported_setpoint(command + 0.5)
            self.assertNotIn(head, app.state["paused"])
        entries = self.regulator_entries("regulator_readback_mismatch")
        self.assertEqual(
            [(e["commanded_c"], e["reported_c"]) for e in entries],
            [(22.5, 23.0), (24.5, 25.0)],
        )
        self.assertEqual(
            sum('"kind": "regulator_readback_mismatch"' in msg for _, msg in app.logs),
            2,
        )
        self.states[entity]["attributes"]["temperature"] = 24.5
        reported_setpoint(25.0, user_id="human")
        self.assertIn(head, app.state["paused"])

    def test_regulator_verify_omits_unspecified_fan_mode(self):
        app = self.regulator_app()
        self.states["climate.unit_a"]["attributes"].pop("fan_modes")
        self.regulator_tick(app)
        self.regulator_tick(app, 5)
        _, _, _, kwargs = next(timer for timer in app.timers if timer[0] == "in")
        self.assertEqual(kwargs["checks"], {"climate.unit_a": {"hvac_mode": "heat"}})

    def test_head_not_in_regulator_heads_uses_legacy_path(self):
        app = self.regulator_app(regulator_heads=["zone_d"])
        self.regulator_plan(temperature=24.0, fan_mode="60%")
        self.assertEqual(
            [d for _, d in self.regulator_tick(app)],
            [
                {"entity_id": "climate.unit_a", "temperature": 24.0},
                {"entity_id": "climate.unit_a", "fan_mode": "60%"},
            ],
        )
        self.assertEqual(self.regulator_entries(), [])

    def test_sensor_events_are_debounced_per_head(self):
        app = self.regulator_app()
        self.regulator_tick(app)
        self.now += timedelta(minutes=1)
        events = [
            entry for entry in app.listeners if entry[1] == HEADS["zone_c"]["sensor"]
        ]
        self.assertEqual(len(events), 1)
        cb, entity, kw = events[0]
        for seconds, temp in ((0, 21.7), (20, 21.8), (40, 21.9)):
            self.now += timedelta(seconds=seconds)
            self.room_reading(temp)
            cb(entity, "state", None, str(temp), **kw)
        self.assertEqual(
            [e["room_temp_c"] for e in self.regulator_entries()], [21.5, 21.7, 21.9]
        )

    def test_dry_run_sensor_event_does_not_evaluate_persist_or_publish(self):
        app = self.regulator_app(regulator_dry_run=True)
        self.regulator_plan(temperature=24.0, fan_mode="60%")
        self.regulator_tick(app)
        with (
            patch.object(ex, "regulate") as regulate,
            patch.object(app, "_persist") as persist,
            patch.object(app, "_publish") as publish,
        ):
            self.assertEqual(self.regulator_event(app, 21.75, seconds=60), [])
        regulate.assert_not_called()
        persist.assert_not_called()
        publish.assert_not_called()
        self.set_mode(app, "versuch")
        self.assertEqual([e["room_temp_c"] for e in self.regulator_entries()], [21.5])
        self.regulator_tick(app, minutes=4, room=21.75)
        self.assertEqual(
            [e["room_temp_c"] for e in self.regulator_entries()], [21.5, 21.75]
        )

    def test_boost_ends_even_when_regular_step_is_rate_limited(self):
        app = self.regulator_app(room=21.25, regulator_step_min=60)
        self.regulator_tick(app)
        self.assertEqual(self.states["climate.unit_a"]["attributes"]["fan_mode"], "40%")
        self.plan = make_plan(
            now=NOW + timedelta(minutes=29), schema=2, heads=self.plan["heads"]
        )
        self.assertEqual(self.regulator_tick(app, 29, room=21.5), [])
        self.assertEqual(
            self.regulator_tick(app, 1, room=21.5),
            [
                (
                    "climate/set_fan_mode",
                    {"entity_id": "climate.unit_a", "fan_mode": "20%"},
                )
            ],
        )
        self.assertEqual(self.regulator_tick(app, 5, room=21.5), [])

    def test_malformed_regulator_state_logged_and_reset_per_head(self):
        state = ex.default_state(NOW)
        state["room_regulator"] = {
            "zone_c": {"last_step_at": "invalid"},
            "zone_d": {
                "hold": {"none": 23.0},
                "last_learn_at": {"none": iso(NOW)},
            },
        }
        ex.save_state(self.args["state_file"], state)
        app = self.regulator_app()
        self.assertTrue(
            any("zone_c" in msg for level, msg in app.logs if level == "ERROR")
        )
        self.assertEqual(self.regulator_tick(app), [])
        self.assertTrue(self.regulator_tick(app, 5))
        persisted, error = ex.load_state(self.args["state_file"], NOW)
        self.assertIsNone(error)
        self.assertEqual(
            persisted["room_regulator"]["zone_d"]["hold_offset"], {"none": 1.0}
        )
        self.assertIsNotNone(persisted["room_regulator"]["zone_c"]["last_step_at"])

    def test_ratchet_state_file_loads_new_and_old_room_fields(self):
        state = ex.default_state(self.now)
        old = {"hold_offset": {"5.0": 1.76}}
        new = {
            **old,
            "last_floor_rise_at": self.now.isoformat(),
            "last_overshoot_at": self.now.isoformat(),
            "overshoot_km": 14.0,
            "settled_room_c": {"5.0": {"23.0": 22.55}},
        }
        state["room_regulator"] = {"zone_c": new, "zone_d": old}
        ex.save_state(self.args["state_file"], state)
        app = self.regulator_app()
        stored = app.state["room_regulator"]
        for key, value in new.items():
            self.assertEqual(stored["zone_c"][key], value)
        self.assertEqual(stored["zone_d"]["hold_offset"], old["hold_offset"])
        self.assertEqual(stored["zone_d"]["overshoot_km"], 0.0)
        self.assertIsNone(stored["zone_d"]["last_floor_rise_at"])
        self.assertEqual(stored["zone_d"]["settled_room_c"], {})

    def test_invalid_settled_temperature_only_drops_that_entry(self):
        state = ex.default_state(self.now)
        head = "zone_c"
        state["room_regulator"][head] = {
            "hold_offset": {"5.0": 1.76},
            "overshoot_km": 14.0,
            "settled_room_c": {
                "0.0": {"24.0": 22.5},
                "5.0": {"22.0": "bad", "23.0": 22.55},
            },
        }
        ex.save_state(self.args["state_file"], state)
        app = self.regulator_app()
        stored = app.state["room_regulator"][head]
        self.assertEqual(stored["hold_offset"], {"5.0": 1.76})
        self.assertEqual(stored["overshoot_km"], 14.0)
        self.assertEqual(
            stored["settled_room_c"], {"0.0": {"24.0": 22.5}, "5.0": {"23.0": 22.55}}
        )
        self.assertTrue(
            any(
                level == "WARNING" and head in msg and "22.0" in msg
                for level, msg in app.logs
            )
        )

    def test_initialize_registers_everything(self):
        app = self.make_app()
        self.assertEqual(app.timers[0][0], "every")
        self.assertEqual(app.timers[0][2], 300)
        climate_listeners = [entity for _, entity, kw in app.listeners if "head" in kw]
        self.assertEqual(
            sorted(climate_listeners), sorted(h["climate"] for h in HEADS.values())
        )
        self.assertTrue(
            all(kw.get("attribute") == "all" for _, _, kw in app.listeners[1:])
        )

    def test_reinitialize_retires_old_callbacks(self):
        # AppDaemon 4.5 re-ran initialize() after an HA reconnect without
        # stopping the app; both timers then actuated the same units.
        app = self.make_app()
        self.set_mode(app, "versuch")
        _, old_timer, _, old_kw = app.timers[0]
        old_mode_cb, _, old_mode_kw = app.listeners[0]
        app.initialize()
        app.calls.clear()
        app.set_states.clear()
        old_timer(**old_kw)
        old_mode_cb(
            "input_select.ac_optimizer_modus", None, None, "versuch", **old_mode_kw
        )
        self.assertEqual((app.calls, app.set_states), ([], []))
        _, new_timer, _, new_kw = app.timers[-1]
        new_timer(**new_kw)
        self.assertTrue(app.set_states)  # the current generation still runs

    def test_aus_fetches_and_publishes_but_never_acts(self):
        app = self.make_app()
        app._on_timer(gen=app._gen)
        self.assertEqual(app.calls, [])
        entity, kw = app.set_states[-1]
        self.assertEqual(entity, "sensor.ac_optimizer_status")
        self.assertEqual(kw["state"], "aus")
        for key in (
            "plan_age_min",
            "block",
            "arm",
            "plan_valid",
            "paused_heads",
            "excluded_heads",
            "last_actions",
            "last_error",
            "managed_heads",
        ):
            self.assertIn(key, kw["attributes"])
        self.assertTrue(kw["attributes"]["plan_valid"])
        self.assertEqual(kw["attributes"]["arm"], "fan_40")
        self.assertEqual(kw["attributes"]["plan_age_min"], 1.0)

    def test_takeover_acts_and_restores(self):
        app = self.make_app()
        app._on_timer(gen=app._gen)
        app.service_result = {"result": {"context": {"user_id": "ad-user"}}}
        self.set_mode(app, "versuch")
        services = [c[0] for c in app.calls]
        self.assertEqual(services[0], "scene/create")
        self.assertEqual(
            services[1:],
            ["climate/set_fan_mode", "climate/set_hvac_mode"],  # zone C fan, zone D off
        )
        self.assertEqual(app.state["ad_user_id"], "ad-user")
        verify = [t for t in app.timers if t[0] == "in"]
        self.assertEqual(len(verify), 2)
        # action log + persisted state
        lines = Path(self.args["action_log"]).read_text().splitlines()
        self.assertEqual(json.loads(lines[0])["kind"], "snapshot")
        saved = json.loads(Path(self.args["state_file"]).read_text())
        self.assertTrue(saved["snapshot"])
        # restore once on aus
        self.states["scene.ac_optimizer_takeover"] = ha_state("2026-11-02")
        app.calls.clear()
        app.timers.clear()
        self.set_mode(app, "aus")
        self.assertEqual([service for service, _ in app.calls], ["scene/apply"])
        self.assertEqual(
            set(app.calls[0][1]["entities"]),
            {unit["climate"] for unit in HEADS.values()},
        )
        self.assertTrue(app.state["snapshot"])  # not dropped before verification
        for cfg in HEADS.values():  # the scene did its job
            self.states[cfg["climate"]] = climate_ha()
        self.fire_verify(app)
        self.assertIsNone(app.state["snapshot"])
        app.calls.clear()
        self.now += timedelta(minutes=10)
        app._on_timer(gen=app._gen)
        self.set_mode(app, "aus")
        self.assertEqual(app.calls, [])

    def test_restore_retried_until_verified(self):
        app = self.make_app()
        app._on_timer(gen=app._gen)
        self.set_mode(app, "versuch")
        app.calls.clear()
        app.timers.clear()
        self.set_mode(app, "aus")  # scene missing -> scene/apply
        self.assertEqual(app.calls[0][0], "scene/apply")
        self.fire_verify(app)  # zone C/zone D still differ -> not confirmed
        self.assertTrue(app.state["snapshot"])
        app.calls.clear()
        self.now += timedelta(minutes=ex.EMERGENCY_RETRY_MIN)
        self.plan = make_plan(now=self.now)
        app._on_timer(gen=app._gen)
        self.assertEqual([c[0] for c in app.calls], ["scene/apply"])

    def test_restart_keeps_snapshot_and_mode(self):
        app = self.make_app()
        self.set_mode(app, "versuch")
        app2 = self.make_app()
        app2.calls.clear()
        app2._on_timer(gen=app2._gen)
        self.assertNotIn("scene/create", [c[0] for c in app2.calls])
        self.assertTrue(app2.state["snapshot"])

    def test_override_listener(self):
        app = self.make_app()
        app._on_timer(gen=app._gen)
        self.set_mode(app, "versuch")
        cb = app.listeners[1][0]
        entity = "climate.unit_a"
        # own change (expected 40%) -> no pause
        cb(
            entity,
            "all",
            climate_ha(),
            climate_ha(fan="40%", user_id="?"),
            head="zone_c",
            gen=app._gen,
        )
        self.assertEqual(app.state["paused"], {})
        # human change -> pause + status
        self.now += timedelta(minutes=4)
        cb(
            entity,
            "all",
            climate_ha(fan="40%"),
            {
                **climate_ha(temp=24.0, fan="40%", user_id="human"),
                "last_updated": iso(self.now),
            },
            head="zone_c",
            gen=app._gen,
        )
        self.assertIn("zone_c", app.state["paused"])
        attrs = app.set_states[-1][1]["attributes"]
        self.assertIn("zone_c", attrs["paused_heads"])
        self.assertEqual(attrs["last_actions"][-1]["kind"], "override")

    def test_climate_initialization_ignores_restored_attributes(self):
        app = self.make_app()
        self.states[app.mode_entity] = ha_state("versuch")
        entity = "climate.unit_a"
        app._on_climate(
            entity,
            "all",
            climate_ha(fan="auto"),
            climate_ha(fan="20%"),
            head="zone_c",
            gen=app._gen,
        )
        self.assertEqual(app.state["paused"], {})

    def test_climate_reconnect_grace_then_manual_override(self):
        app = self.make_app()
        self.states[app.mode_entity] = ha_state("versuch")
        entity, head = "climate.unit_a", "zone_c"
        self.now += timedelta(minutes=10)  # initialization grace has ended

        def update(hvac, attrs=None, user=None):
            old = self.states[entity]
            new = ha_state(hvac, attrs, user_id=user, updated=self.now)
            self.states[entity] = new
            app._on_climate(entity, "all", old, new, head=head, gen=app._gen)

        update("unavailable")
        self.now += timedelta(seconds=30)
        update("off", {"temperature": None, "fan_mode": None})
        self.now += timedelta(seconds=30)
        update("heat", {"temperature": 22.0, "fan_mode": "20%"})
        self.assertEqual(app.state["paused"], {})

        self.now += timedelta(minutes=10)
        update("heat", {"temperature": 23.0, "fan_mode": "20%"}, user="human")
        self.assertEqual(
            app.state["paused"][head], ex.to_iso(self.now + timedelta(hours=4))
        )

    def test_override_ignored_outside_versuch(self):
        app = self.make_app()
        cb = app.listeners[1][0]
        cb(
            "climate.unit_a",
            "all",
            climate_ha(),
            climate_ha(temp=24.0),
            head="zone_c",
            gen=app._gen,
        )
        self.assertEqual(app.state["paused"], {})

    def test_maintenance_pauses_commands_and_overrides_then_resumes(self):
        helper = ex.MAINTENANCE_ENTITY
        self.args["maintenance_enabled"] = True
        self.states[helper] = ha_state("off")
        app = self.make_app()
        app._on_timer(gen=app._gen)
        self.set_mode(app, "versuch")
        snapshot = app.state["snapshot"]
        app.calls.clear()
        self.now += timedelta(minutes=16)

        def set_maintenance(state):
            self.states[helper] = ha_state(state, updated=self.now)
            cb = next(cb for cb, entity, _ in app.listeners if entity == helper)
            cb(helper, None, None, state, gen=app._gen)

        set_maintenance("on")
        self.states["sensor.room_a"] = ha_state("18", updated=self.now)
        entity = "climate.unit_a"
        manual = ha_state(
            "off",
            {
                "current_temperature": 18,
                "min_temp": 16,
                "max_temp": 30,
                "target_temp_step": 0.5,
            },
            user_id="human",
            updated=self.now,
        )
        self.states[entity] = manual
        app._on_climate(
            entity, "all", climate_ha(), manual, head="zone_c", gen=app._gen
        )
        app._on_timer(gen=app._gen)
        self.assertEqual(app.set_states[-1][1]["state"], "wartung")
        self.assertEqual(app.state["paused"], {})
        self.assertEqual(app.calls, [])

        self.now += timedelta(minutes=1)
        set_maintenance("unavailable")
        self.assertEqual(app.set_states[-1][1]["state"], "wartung_unbekannt")
        self.assertEqual(app.calls, [])
        self.now += timedelta(minutes=1)
        set_maintenance("off")
        self.assertEqual(app.set_states[-1][1]["state"], "versuch")
        self.assertIn("climate/set_hvac_mode", [name for name, _ in app.calls])
        self.assertEqual(app.state["snapshot"], snapshot)
        app._on_climate(
            entity, "all", climate_ha(), manual, head="zone_c", gen=app._gen
        )
        self.assertEqual(app.state["paused"], {})
        self.assertFalse(
            any(a["kind"] == "override" for a in app.state["last_actions"])
        )

    def test_cycle_crossing_maintenance_waits_for_a_new_decision(self):
        helper = ex.MAINTENANCE_ENTITY
        self.args["maintenance_enabled"] = True
        self.states[helper] = ha_state("off")
        self.states["input_select.ac_optimizer_modus"] = ha_state("versuch")
        app = self.make_app()

        def fetch_during_maintenance():
            self.states[helper] = ha_state("on", updated=self.now)
            self.now += timedelta(seconds=1)
            self.states[helper] = ha_state("off", updated=self.now)
            return raw(self.plan)

        app._fetch_raw = fetch_during_maintenance
        app._on_timer(gen=app._gen)
        self.assertEqual(app.calls, [])
        self.assertIsNone(app.state["snapshot"])
        app._on_mode(helper, None, "on", "off", gen=app._gen)
        self.assertIn("climate/set_fan_mode", [name for name, _ in app.calls])

    def test_bad_plan_rejected_and_reported(self):
        self.plan["signature"] = "f" * 64
        app = self.make_app()
        self.set_mode(app, "versuch")
        app.calls.clear()
        app._on_timer(gen=app._gen)
        self.assertEqual(app.calls, [])
        attrs = app.set_states[-1][1]["attributes"]
        self.assertFalse(attrs["plan_valid"])
        self.assertIn("bad signature", app.plan_error)

    def test_verify_mismatch_logged(self):
        app = self.make_app()
        app.apply_calls = False  # device ignores the command
        app._on_timer(gen=app._gen)
        self.set_mode(app, "versuch")
        cb = [t for t in app.timers if t[0] == "in"][0]
        cb[1](**cb[3])  # state never changed -> mismatch
        self.assertIn("verify", app.last_error)
        self.assertEqual(app.state["last_actions"][-1]["kind"], "verify_mismatch")

    def test_shadow_plan_no_actuation_even_in_emergency(self):
        self.plan = make_plan(mode="shadow")
        self.states["sensor.room_a"] = ha_state("19.0")
        self.states["sensor.room_b"] = ha_state("24.5")
        app = self.make_app()
        app._on_timer(gen=app._gen)
        self.set_mode(app, "versuch")
        self.assertEqual([c for c in app.calls if c[0].startswith("climate/")], [])
        # planner goes silent: last accepted plan was shadow -> still nothing
        self.now += timedelta(hours=2)
        app._fetch_raw = lambda: (_ for _ in ()).throw(OSError("down"))
        app._on_timer(gen=app._gen)
        self.assertEqual([c for c in app.calls if c[0].startswith("climate/")], [])

    def test_failed_emergency_call_retried_and_excluded_only_after_success(self):
        self.states["sensor.room_a"] = ha_state("20.0")
        app = self.make_app()
        app.fail_services = {"climate/set_temperature"}
        app._on_timer(gen=app._gen)
        app.timers.clear()
        self.set_mode(app, "versuch")
        self.assertIn("set_temperature", app.last_error)
        self.assertEqual(app.state["excluded"], {})
        self.assertNotIn("zone_c", app.state["last_change"])
        app.fail_services = set()
        app.calls.clear()
        self.now += timedelta(minutes=ex.EMERGENCY_RETRY_MIN)
        self.plan = make_plan(now=self.now)
        self.states["sensor.room_a"] = ha_state("20.0", updated=self.now)
        app._on_timer(gen=app._gen)
        self.assertIn(
            (
                "climate/set_temperature",
                {"entity_id": "climate.unit_a", "temperature": 22.5},
            ),
            app.calls,
        )
        self.assertEqual(app.state["excluded"], {})  # not yet verified
        self.fire_verify(app)
        self.assertIn("zone_c", app.state["excluded"])

    def test_rejected_fetch_drops_cached_plan(self):
        app = self.make_app()
        app._on_timer(gen=app._gen)  # valid plan cached (zone C fan 40%, zone D off)
        self.assertTrue(app.set_states[-1][1]["attributes"]["plan_valid"])
        self.plan = make_plan(now=self.now)
        self.plan["signature"] = "0" * 64
        app._on_timer(gen=app._gen)
        app.calls.clear()
        self.set_mode(app, "versuch")
        self.assertEqual([c for c in app.calls if c[0].startswith("climate/")], [])
        self.assertFalse(app.set_states[-1][1]["attributes"]["plan_valid"])
        # stale timer still counts from the last VALID plan
        self.assertEqual(app.state["last_valid_plan_at"], ex.to_iso(NOW))

    def test_transport_error_keeps_valid_cached_plan(self):
        app = self.make_app()
        app._on_timer(gen=app._gen)
        app._fetch_raw = lambda: (_ for _ in ()).throw(OSError("timeout"))
        app._on_timer(gen=app._gen)
        self.assertTrue(app.set_states[-1][1]["attributes"]["plan_valid"])

    def test_return_air_freshness_from_current_temperature_changes(self):
        self.states["climate.unit_e"] = climate_ha(cur=20.0)  # updated NOW
        app = self.make_app()
        app._on_timer(gen=app._gen)
        self.set_mode(app, "versuch")
        zone_a = [c for c in app.calls if c[1].get("entity_id") == "climate.unit_e"]
        self.assertEqual(zone_a, [])  # first reading: change time unknown -> stale
        cb = app.listeners[1][0]
        app.state["ad_user_id"] = "ad"
        # a setpoint change bumps last_updated but is no new temperature reading
        cb(
            "climate.unit_e",
            "all",
            climate_ha(cur=20.0),
            climate_ha(temp=22.5, cur=20.0, user_id="ad"),
            head="zone_a",
            gen=app._gen,
        )
        app.calls.clear()
        app._on_mode(
            "input_select.ac_optimizer_modus", None, None, "versuch", gen=app._gen
        )
        self.assertEqual(
            [c for c in app.calls if c[1].get("entity_id") == "climate.unit_e"], []
        )
        # the reading itself changes -> fresh -> emergency (< 21)
        self.states["climate.unit_e"] = climate_ha(cur=19.5)
        cb(
            "climate.unit_e",
            "all",
            climate_ha(cur=20.0),
            climate_ha(cur=19.5),
            head="zone_a",
            gen=app._gen,
        )
        app._on_mode(
            "input_select.ac_optimizer_modus", None, None, "versuch", gen=app._gen
        )
        self.assertIn(
            (
                "climate/set_temperature",
                {"entity_id": "climate.unit_e", "temperature": 22.5},
            ),
            app.calls,
        )
        # reading frozen for > 30 min -> stale again
        self.assertEqual(
            ex.return_air_view(app.state, "zone_a", NOW + timedelta(minutes=31))[
                "age_min"
            ],
            31.0,
        )

    def test_callbacks_never_raise(self):
        app = self.make_app()

        def boom():
            raise RuntimeError("network down")

        app._fetch_raw = boom
        app.get_state = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ws"))
        app._on_timer(gen=app._gen)
        app._on_mode("x", None, None, "versuch")
        self.assertIn("RuntimeError", app.last_error)

    def test_room_sensor_freshness_from_timestamps(self):
        app = self.make_app()
        self.set_mode(app, "versuch")
        self.now = NOW + timedelta(minutes=31)  # all sensors now stale
        self.plan = make_plan(now=self.now, heads={"zone_d": OFF})
        self.states["climate.unit_c"] = climate_ha()
        app.calls.clear()
        app._on_timer(gen=app._gen)
        self.assertNotIn(
            (
                "climate/set_hvac_mode",
                {"entity_id": "climate.unit_c", "hvac_mode": "off"},
            ),
            app.calls,
        )

    def test_ems_lease_preserves_regular_room_targets_for_expired_plan_fallback(self):
        app = self.regulator_app()
        head = "zone_c"
        app._refresh_plan(self.now)
        regular = copy.deepcopy(app.state["room_targets"])
        self.assertEqual(regular[head]["target_c"], 22.0)

        self.now += timedelta(minutes=5)
        self.plan = make_plan(
            now=self.now,
            schema=2,
            heads=self.plan["heads"],
            valid_until=iso(self.now + timedelta(minutes=2)),
            ems_lease=True,
        )
        self.plan["block"]["arm"] = ex.SELECTION_ARM
        self.regulator_plan(target_c=22.5, in_set=True)
        app._refresh_plan(self.now)
        self.assertIsNone(app.plan_error)
        self.assertEqual(app.plan["heads"][head]["target_c"], 22.5)
        self.assertEqual(app.state["room_targets"], regular)

        self.regulator_tick(app, minutes=3, room=21.8)
        self.assertIsNone(app._current_plan(self.now))
        self.assertEqual(self.regulator_entries()[-1]["target"], regular[head])

    def test_out_of_set_uses_newest_timestamp_from_ha_state(self):
        app = self.regulator_app(room=22.5)
        head = "zone_c"
        self.plan["block"]["arm"] = ex.SELECTION_ARM
        self.regulator_plan(in_set=False, legacy_hvac_mode="off")
        self.states[HEADS[head]["sensor"]]["last_reported"] = iso(
            NOW - timedelta(minutes=31)
        )
        self.states[HEADS[head]["climate"]]["state"] = "off"
        self.assertEqual(self.regulator_tick(app), [])


if __name__ == "__main__":
    unittest.main()
