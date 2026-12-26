"""MPC fan trials and learned fan levels through HA's single writer."""

from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq.core import fan_response as fr

from integration_tests.test_fan_native import (
    CLIMATE,
    DOWN,
    ROOM,
    ROOM_ATTRS,
    UP,
    echo,
    fan_plant as fan_plant,
    observe,
    refresh,
)
from integration_tests.test_mpc_live import CONFIG, meters

WIDE = {"min_c": 21.0, "max_c": 23.0}
TRIAL = {
    "config": {
        **CONFIG,
        "fan_exploration": True,
        "units": [{"climate": CLIMATE, "temperature": ROOM, **WIDE}],
    },
    "attrs": {"temperature": 22},
}
RAISED = {**TRIAL, "attrs": {"temperature": 22, "fan_mode": "40%"}}


def proven(outdoor=10.0, n=3):
    """A fan response with n completed 20 % -> 40 % trials in this weather."""
    bin_ = str(int(outdoor // fr.OUTDOOR_BIN_K))
    return {
        CLIMATE: {
            "schema": fr.SCHEMA,
            "source": ROOM,
            "starts": [],
            "trial": None,
            "results": {"20>40": {bin_: [n, 0.08, n, 60.0]}},
            "last": None,
        }
    }


def own(native, action, age=1000):
    native.data["fan_owned"] = {
        "action": action,
        "entity": CLIMATE,
        "before": "20%",
        "settings": native.data["observed"][CLIMATE].copy(),
        "at": dt_util.utcnow().timestamp() - age,
        "room_c": 21.6,
    }


@pytest.mark.parametrize("fan_plant", [{"attrs": {"fan_mode": "40%"}}], indirect=True)
@pytest.mark.parametrize("action", ["mpc", "mpc_trial", "assist"])
async def test_mpc_fan_not_auto_returned_after_900s(hass, fan_plant, freezer, action):
    entry, writes, _, _ = fan_plant
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    own(native, action)
    await observe(hass, entry, freezer, 60, "21.6")
    # The legacy assist hands back after 15 minutes, an MPC trial after 45.
    assert writes == ([DOWN] if action == "assist" else [])
    if action == "mpc_trial":
        native.data["fan_owned"]["at"] -= 1800
        await observe(hass, entry, freezer, 60, "21.6")
        assert writes == [DOWN]
    if action == "mpc":
        # Still owned: noise feedback hands it back.
        (sensor,) = hass.data["climatiq"]
        sensor.comfort_records.append(
            {
                "climate": CLIMATE,
                "feedback": "too_loud",
                "at": dt_util.utcnow().isoformat(),
            }
        )
        await observe(hass, entry, freezer, 60, "21.6")
        assert writes == [DOWN]


@pytest.mark.parametrize("fan_plant", [RAISED], indirect=True)
@pytest.mark.parametrize("action", ["mpc", "mpc_trial", "assist"])
async def test_priority_not_set_for_mpc_trial(hass, fan_plant, freezer, action):
    from custom_components.climatiq.mpc import PredictiveControl

    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    own(native, action, age=60)
    seen = []
    original = PredictiveControl.decide

    async def spy(self, units, command, priority):
        seen.append(priority)
        return await original(self, units, command, priority)

    with patch.object(PredictiveControl, "decide", spy):
        meters(hass)
        await observe(hass, entry, freezer, 30, "22.0")
    assert seen == [action == "assist"]


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_quiet_block_prevents_trial_and_raise(hass, fan_plant, freezer):
    from custom_components.climatiq.mpc import _fan_choices

    entry, _, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    mpc = native.mpc
    # Ignore any trial that started during setup: this checks the options.
    unit = {**mpc.reference_frame["units"][0], "room_c": 21.6, "locked": False}
    mpc.fan_response = {}
    now = dt_util.utcnow()
    profile = {"mode": "heat", "setpoint_c": 22}
    # Without a proven effect a raise is never a planner option.
    assert _fan_choices(native, 0, profile, unit, now) == {}
    mpc.fan_response = proven()
    assert _fan_choices(native, 0, profile, unit, now) == {40: "40%"}
    assert mpc.fan_trial_due(0, unit, now)["reason"] == "proven"
    (sensor,) = hass.data["climatiq"]
    sensor.comfort_records.append(
        {"climate": CLIMATE, "feedback": "too_loud", "at": now.isoformat()}
    )
    assert _fan_choices(native, 0, profile, unit, now) == {}
    mpc.fan_response = {}
    assert mpc.fan_trial_due(0, {**unit, "room_c": 22.0, "trend": 0}, now) == {
        "due": False,
        "reason": "quiet_feedback",
    }


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
@pytest.mark.parametrize(
    "veto", ["window", "noise", "draft", "defrost", "ceiling", "floor", "unproven"]
)
async def test_mpc_fan_raise_vetoes(hass, fan_plant, freezer, veto):
    from custom_components.climatiq.mpc import _fan_choices

    entry, _, _, _ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    fan = native.fan
    native.mpc.fan_response = proven()
    unit = {**native.mpc.reference_frame["units"][0], "room_c": 21.6}
    now = dt_util.utcnow()
    profile = {"mode": "heat", "setpoint_c": 22}
    assert _fan_choices(native, 0, profile, unit, now) == {40: "40%"}
    if veto in ("noise", "draft"):
        (sensor,) = hass.data["climatiq"]
        sensor.comfort_records.append(
            {
                "climate": CLIMATE,
                "feedback": "too_loud" if veto == "noise" else "draft",
                "at": now.isoformat(),
            }
        )
    if veto == "defrost":
        fan.inhibited = True
    if veto == "unproven":
        native.mpc.fan_response = proven(n=2)
    config = {**fan.config}
    if veto == "window":
        config["fan_end_hour"] = 1
    if veto == "floor":
        config["fan_min_percent"] = 40
    if veto == "ceiling":
        config["fan_max_percent"] = 20
    with patch.object(fan, "config", config):
        assert not _fan_choices(native, 0, profile, unit, now)


@pytest.mark.parametrize(
    "fan_plant",
    [TRIAL],
    indirect=True,
)
async def test_legacy_exploration_disabled_while_mpc_controls(hass, fan_plant, freezer):
    from custom_components.climatiq.fan_control import FanControl

    entry, writes, _, _ = fan_plant
    calls = []
    original = FanControl.cycle

    async def spy(self, *args, **kwargs):
        calls.append(kwargs.get("explore_only", False))
        return await original(self, *args, **kwargs)

    with patch.object(FanControl, "cycle", spy):
        for _ in range(6):
            meters(hass)
            await observe(hass, entry, freezer, 240, "22.0")
    assert True not in calls
    assert not entry.runtime_data.native.fan.ledger.get("trial")


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_trial_runs_end_to_end_with_setpoint_held(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    native = entry.runtime_data.native
    mpc = native.mpc
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    started = None
    for k in range(30):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.0")
        if fr.locked(mpc.fan_response, CLIMATE) and started is None:
            started = len(writes)
        if writes[-1:] == [UP]:
            break
    assert started is not None and writes[started:] == [UP]
    trial = mpc.fan_response[CLIMATE]["trial"]
    assert trial["phase"] == "probe_pending"
    assert mpc.diagnostics["reason"] == "fan_trial"
    await echo(hass, entry, "40%")
    assert CLIMATE not in native.data["paused"]
    assert native.data["fan_owned"]["action"] == "mpc_trial"
    for k in range(16):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.1")
        if writes[-1:] == [DOWN]:
            break
    # The setpoint never moved during the trial.
    assert writes[started:] == [UP, DOWN]
    await echo(hass, entry, "20%")
    meters(hass)
    await observe(hass, entry, freezer, 60, "22.1")
    last = mpc.fan_response[CLIMATE]["last"]
    assert last["outcome"] == "completed" and last["fan"] == 40
    assert not fr.locked(mpc.fan_response, CLIMATE)
    assert mpc.fan_response[CLIMATE]["results"]["20>40"]
    decision = mpc.diagnostics
    assert decision["fan_response"][CLIMATE]["results"]["20>40"]
    assert decision["fan_response"][CLIMATE]["next"]["reason"] in (
        "spacing",
        "trial_active",
    )
    await mpc.save()
    saved = await mpc.store.async_load()
    assert saved["fan_response"] == mpc.fan_response


@pytest.mark.parametrize(
    "fan_plant",
    [{**TRIAL, "config": {**TRIAL["config"], "fan_exploration": False}}],
    indirect=True,
)
async def test_unproven_fan_results_plan_identically(hass, fan_plant, freezer):
    """Neutral: without a proven pair, plans equal those with no fan learning."""
    from copy import deepcopy

    from custom_components.climatiq.mpc import PredictiveControl

    entry, writes, _, _ = fan_plant
    original = PredictiveControl.decide
    compared = []

    async def twice(self, units, command, priority):
        keep = ("native", "hass", "config", "store", "_profile_lock")
        before = {k: deepcopy(v) for k, v in vars(self).items() if k not in keep}
        outcomes = []
        for state in ({}, proven(n=2)):
            for k, v in deepcopy(before).items():
                setattr(self, k, v)
            self.fan_response = state
            selection = await original(
                self, deepcopy(units), deepcopy(command), priority
            )
            outcomes.append((selection, deepcopy(self.rollout and self.rollout[1])))
        assert outcomes[0] == outcomes[1]
        compared.append(outcomes[1])
        return selection

    with patch.object(PredictiveControl, "decide", twice):
        for room in ("21.4", "21.6", "22.4"):
            meters(hass)
            await observe(hass, entry, freezer, 240, room)
    assert any(plan for _, plan in compared)
