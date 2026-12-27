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
    # Without a proven effect only the conventional assist is offered.
    assert _fan_choices(native, 0, profile, unit, now) == {40: "40%"}
    assert "fan_proven" not in unit
    mpc.fan_response = proven()
    assert _fan_choices(native, 0, profile, unit, now) == {40: "40%"}
    assert unit["fan_proven"] == [40]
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
    "veto", ["window", "noise", "draft", "defrost", "ceiling", "floor"]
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
        keep = ("native", "host", "config", "store", "_profile_lock")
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


async def to_probe(hass, entry, freezer, writes):
    """Run until the trial writes its probe. Returns the write count before."""
    mpc = entry.runtime_data.native.mpc
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    started = None
    for _ in range(30):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.0")
        if fr.locked(mpc.fan_response, CLIMATE) and started is None:
            started = len(writes)
        if writes[-1:] == [UP]:
            return started
    raise AssertionError("no probe")


async def probing(hass, entry, freezer, writes):
    started = await to_probe(hass, entry, freezer, writes)
    await echo(hass, entry, "40%")
    meters(hass)
    await observe(hass, entry, freezer, 60, "22.0")
    assert fr.phase(entry.runtime_data.native.mpc.fan_response, CLIMATE) == "probe"
    return started


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_correction_mid_probe_returns_fan_first(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    started = await probing(hass, entry, freezer, writes)
    # Past the shared change interval of the probe write, still mid-probe.
    for _ in range(4):
        meters(hass)
        await observe(hass, entry, freezer, 240, "22.0")
    assert fr.phase(entry.runtime_data.native.mpc.fan_response, CLIMATE) == "probe"
    with (
        patch(
            "custom_components.climatiq.ha_host.control",
            return_value={"index": 0, "from_c": 22, "to_c": 22.5},
        ),
        patch("custom_components.climatiq.native._safe_step", return_value=True),
    ):
        meters(hass)
        await observe(hass, entry, freezer, 60, "22.0")
        # The raised fan goes back before any setpoint correction.
        assert writes[started:] == [UP, DOWN]
        mpc = entry.runtime_data.native.mpc
        assert mpc.fan_response[CLIMATE]["last"]["reason"] == "correction"
        await echo(hass, entry, "20%")
        meters(hass)
        await observe(hass, entry, freezer, 60, "22.0")
    assert not fr.locked(mpc.fan_response, CLIMATE)
    assert all(w[0] != "set_fan_mode" for w in writes[started + 2 :])


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_restart_after_probe_written_returns_fan(hass, fan_plant, freezer):
    from copy import deepcopy

    entry, writes, _, _ = fan_plant
    mpc = entry.runtime_data.native.mpc
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    baseline = None
    for _ in range(30):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.0")
        stored = await mpc.store.async_load()
        if baseline is None and fr.phase(stored.get("fan_response", {}), CLIMATE):
            baseline = deepcopy(stored)
        if writes[-1:] == [UP]:
            break
    assert fr.phase(baseline["fan_response"], CLIMATE) == "baseline"
    # Every phase change is saved before the write.
    stored = await mpc.store.async_load()
    assert fr.phase(stored["fan_response"], CLIMATE) == "probe_pending"
    await echo(hass, entry, "40%")
    # Lose the later phases, as if Home Assistant stopped before saving them.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await mpc.store.async_save(baseline)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    count = len(writes)
    meters(hass)
    await observe(hass, entry, freezer, 60, "22.0")
    assert writes[count:] == [DOWN]
    mpc = entry.runtime_data.native.mpc
    assert mpc.fan_response[CLIMATE]["last"]["reason"] == "restart"


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_unconfirmed_probe_ends_trial_without_return(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    started = await to_probe(hass, entry, freezer, writes)
    for _ in range(4):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.0")
    mpc = entry.runtime_data.native.mpc
    assert writes[started:] == [UP]
    assert not fr.locked(mpc.fan_response, CLIMATE)
    assert mpc.fan_response[CLIMATE]["last"]["reason"] == "unconfirmed"


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_unconfirmed_return_is_retried_until_confirmed(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    started = await probing(hass, entry, freezer, writes)
    mpc = entry.runtime_data.native.mpc
    for _ in range(20):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.1")
        if writes[-1:] == [DOWN]:
            break
    assert writes[started:] == [UP, DOWN]
    # No echo: the readback expires and the unit pauses, but the trial keeps
    # owning the hand-back and writes it again once control resumes.
    for _ in range(20):
        meters(hass)
        await observe(hass, entry, freezer, 240, "22.1")
        assert fr.phase(mpc.fan_response, CLIMATE) == "returning"
        if writes[started:].count(DOWN) == 2:
            break
    assert writes[started:].count(DOWN) == 2
    await echo(hass, entry, "20%")
    meters(hass)
    await observe(hass, entry, freezer, 60, "22.1")
    assert not fr.locked(mpc.fan_response, CLIMATE)


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_unit_switched_off_mid_trial_waits_to_return(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    started = await probing(hass, entry, freezer, writes)
    native = entry.runtime_data.native
    state = hass.states.get(CLIMATE)
    hass.states.async_set(CLIMATE, "off", dict(state.attributes))
    await hass.async_block_till_done()
    for _ in range(3):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.0")
    assert writes[started:] == [UP]
    assert fr.phase(native.mpc.fan_response, CLIMATE) == "returning"
    assert native.mpc.fan_response[CLIMATE]["last"]["reason"] == "off"
    # Back in heat and released by the user: the fan returns.
    hass.states.async_set(CLIMATE, "heat", dict(state.attributes))
    await hass.async_block_till_done()
    native.data["paused"].pop(CLIMATE, None)
    native.data.get("held", {}).pop(CLIMATE, None)
    for _ in range(3):
        meters(hass)
        await observe(hass, entry, freezer, 120, "22.0")
        if writes[-1:] == [DOWN]:
            break
    assert writes[started:] == [UP, DOWN]


CHAIN = {
    **TRIAL,
    "config": {**TRIAL["config"], "fan_max_percent": 60, "fan_exploration": False},
}


@pytest.mark.parametrize("fan_plant", [CHAIN], indirect=True)
async def test_chained_planned_raises_return_to_users_level(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    native = entry.runtime_data.native
    meters(hass)
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    await refresh(hass, entry)
    fan = native.fan
    for before, level in (("20%", "40%"), ("40%", "60%")):
        step = {"action": "mpc", "before": before, "room_c": 21.6}
        await fan._issue(CLIMATE, level, step, dt_util.utcnow(), native.snapshot())
        assert writes[-1] == ("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": level})
        await echo(hass, entry, level)
        assert native.data["fan_owned"]["before"] == "20%"
    # A planned level blocks trials, then noise feedback returns to 20 %.
    (sensor,) = hass.data["climatiq"]
    sensor.comfort_records.append(
        {"climate": CLIMATE, "feedback": "too_loud", "at": dt_util.utcnow().isoformat()}
    )
    meters(hass)
    await observe(hass, entry, freezer, 60, "21.6")
    assert writes[-1] == DOWN
    await echo(hass, entry, "20%")
    assert not native.data.get("fan_owned")
    assert CLIMATE not in native.data["paused"]


@pytest.mark.parametrize(
    "fan_plant", [{**RAISED, "config": {**TRIAL["config"]}}], indirect=True
)
async def test_planned_level_blocks_trials(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    native = entry.runtime_data.native
    own(native, "mpc", age=60)
    unit = {**native.mpc.reference_frame["units"][0], "locked": False}
    assert native.mpc.fan_trial_due(0, unit, dt_util.utcnow()) == {
        "due": False,
        "reason": "planned_level",
    }


async def noise(hass, entry, freezer):
    (sensor,) = hass.data["climatiq"]
    sensor.comfort_records.append(
        {"climate": CLIMATE, "feedback": "too_loud", "at": dt_util.utcnow().isoformat()}
    )
    meters(hass)
    await observe(hass, entry, freezer, 60, "21.6")


@pytest.mark.parametrize("fan_plant", [CHAIN], indirect=True)
async def test_planned_then_assist_raise_returns_to_users_level(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    native = entry.runtime_data.native
    meters(hass)
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    await refresh(hass, entry)
    for action, before, level in (("mpc", "20%", "40%"), ("assist", "40%", "60%")):
        step = {"action": action, "before": before, "room_c": 21.6}
        await native.fan._issue(
            CLIMATE, level, step, dt_util.utcnow(), native.snapshot()
        )
        assert writes[-1] == ("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": level})
        await echo(hass, entry, level)
    assert native.data["fan_owned"]["action"] == "assist"
    assert native.data["fan_owned"]["before"] == "20%"
    await noise(hass, entry, freezer)
    assert writes[-1] == DOWN
    await echo(hass, entry, "20%")
    assert not native.data.get("fan_owned") and CLIMATE not in native.data["paused"]


@pytest.mark.parametrize("fan_plant", [CHAIN], indirect=True)
async def test_assist_then_planned_raise_returns_to_users_level(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    native = entry.runtime_data.native
    meters(hass)
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    await refresh(hass, entry)
    step = {"action": "assist", "before": "20%", "room_c": 21.6, "mpc_target_c": 22}
    await native.fan._issue(CLIMATE, "40%", step, dt_util.utcnow(), native.snapshot())
    await echo(hass, entry, "40%")
    # While the assist owns the fan the MPC does not plan, so it cannot add a
    # planned raise on top; even if it chooses one, nothing is written.
    native.mpc.fan_response = proven()
    with patch(
        "custom_components.climatiq.core.mpc_policy.plan",
        return_value={
            "index": 0,
            "change": {"fan": 60},
            "power_w": [500] * 8,
            "rooms_c": [[21.7]] * 8,
            "steps": [],
            "reason": "more_heat",
            "confidence": 1,
        },
    ):
        meters(hass)
        await observe(hass, entry, freezer, 60, "21.6")
    assert writes == [UP]
    assert native.data["fan_owned"]["before"] == "20%"
    await noise(hass, entry, freezer)
    assert writes[-1] == DOWN
