"""Simulate full heating cycles against the real planner through HA's relay."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from app.fan import plan
from custom_components.climatiq import api, fan_trials
from custom_components.climatiq.fan_levels import next_level
from integration_tests.test_fan_native import (
    CLIMATE,
    DOWN,
    ROOM,
    ROOM_ATTRS,
    UP,
    assisted,
    echo,
    fan_plant as fan_plant,
    observe,
    refresh,
    stalled,
)


@pytest.mark.parametrize(
    "current,expected",
    [
        ("10%", None),
        ("20%", "40%"),
        ("40%", "60%"),
        ("60%", "80%"),
        ("80%", None),
        ("100%", None),
        ("auto", None),
    ],
)
def test_adjacent_with_two_limits(current, expected):
    modes = ["auto", "10%", "20%", "40%", "60%", "80%", "100%"]
    assert next_level(modes, current, 80, 20) == expected


@pytest.mark.parametrize(
    "fan_plant", [{"config": {"fan_exploration": True}}], indirect=True
)
@pytest.mark.parametrize(
    "outcome",
    ["success", "missing_power", "zero_power", "manual", "more_power", "recheck"],
)
async def test_measured_trial_and_restore(hass, fan_plant, freezer, outcome):
    entry, writes, _, _ = fan_plant
    native = entry.runtime_data.native
    fan = native.fan
    # Feed the exact ledger that survives controller reloads, with the last
    # 15 minutes supplied by live HA refreshes below.
    key = fan._trial_key
    fan.outdoor = 7
    fan.watts = 500
    context = key(CLIMATE, "20%", "40%", {"setpoint_c": 24})
    if outcome == "zero_power":
        fan.watts = 0
        assert key(CLIMATE, "20%", "40%", {"setpoint_c": 24}) is None
        fan.watts = 500
    start = dt_util.utcnow().timestamp()
    for seconds in range(-17100, 0, 30):
        fan_trials.tick(fan.ledger, start + seconds, context, 21.8, 500, 7)
    hass.states.async_set(ROOM, "21.8", ROOM_ATTRS)

    async def planner(hass, url, payload):
        assert not payload["assist"]
        return plan(payload)["action"]

    def input_value(hass, entity, now, kind, *args, **kwargs):
        if kind == "temperature":
            return 7
        if kind == "power":
            return meter[0]

    meter = [500]
    coordinator = entry.runtime_data

    def judged_meter(config, now):
        coordinator.power = (meter[0], meter[0])

    with (
        patch(
            "custom_components.climatiq.coordinator._thermal_reading",
            side_effect=input_value,
        ),
        patch.object(coordinator, "_judge_power", side_effect=judged_meter),
        patch("custom_components.climatiq.fan_control.fan_plan", side_effect=planner),
    ):
        await refresh(hass, entry)
        for _ in range(29):
            await observe(hass, entry, freezer, 30, "21.8")
        assert writes == []
        if outcome == "recheck":
            save = native._save

            async def change_after_save():
                await save()
                if native.data["pending"]:
                    hass.states.async_set(ROOM, "21.9", ROOM_ATTRS)

            with patch.object(native, "_save", side_effect=change_after_save):
                await observe(hass, entry, freezer, 30, "21.8")
            assert writes == []
            assert native.data["pending"] is None
            assert fan.ledger["evidence"][context]["attempts"] == 0
            assert fan.ledger["recent"] == []
            assert fan_trials.ready(fan.ledger, context, dt_util.utcnow().timestamp())
            return
        await observe(hass, entry, freezer, 30, "21.8")
        assert writes == [UP]
        assert fan.ledger["reserved_s"] == 900
        await echo(hass, entry, "40%")
        if outcome == "manual":
            await echo(hass, entry, "60%")
            await observe(hass, entry, freezer, 30, "21.8")
            assert writes == [UP]
            assert fan.ledger["trial"] is None
            assert fan.ledger["recent"][-1]["result"] == "aborted"
            return
        if outcome in ("missing_power", "zero_power"):
            meter[0] = 0 if outcome == "zero_power" else None
            await observe(hass, entry, freezer, 30, "21.8")
            assert writes == [UP, DOWN]
            await echo(hass, entry, "20%")
            assert fan.ledger["recent"][-1]["result"] == "aborted"
            return
        meter[0] = 400 if outcome == "success" else 700
        for _ in range(30):
            await observe(hass, entry, freezer, 30, "21.8")
        assert writes == [UP, DOWN]
        await echo(hass, entry, "20%")
        assert fan.ledger["phase"] == "recovery"
        meter[0] = 500
        for _ in range(30):
            await observe(hass, entry, freezer, 30, "21.8")
        assert fan.ledger["phase"] == "idle"
        assert fan.ledger["spent_s"] == 900
        assert fan.ledger["recent"][-1]["result"] == (
            "positive" if outcome == "success" else "negative"
        )
        assert writes == [UP, DOWN]


async def test_noise_feedback_stops_assist(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    sensor = next(s for s in hass.data["climatiq"] if s.climate == CLIMATE)
    await hass.services.async_call(
        "climatiq",
        "feedback",
        {"entity_id": sensor.entity_id, "feedback": "too_loud", "confirmed": True},
        blocking=True,
    )
    await refresh(hass, entry)
    assert writes == [UP, DOWN]
    await echo(hass, entry, "20%")
    await stalled(hass, fan_plant, freezer)
    assert writes == [UP, DOWN]


async def test_no_echo_hands_back_without_retry(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    await stalled(hass, fan_plant, freezer)
    assert writes == [UP]
    freezer.tick(timedelta(seconds=91))
    await refresh(hass, entry)
    assert CLIMATE in entry.runtime_data.native.data["paused"]
    assert "fan_owned" not in entry.runtime_data.native.data
    assert writes == [UP]


async def test_app_cannot_escalate_offer(hass, fan_plant, freezer):
    _, writes, _, reply = fan_plant
    reply["value"] = {"action": "explore", "reason": "unexpected"}
    await stalled(hass, fan_plant, freezer)
    assert writes == []


async def test_app_rejects_unsolicited_target(hass):
    with patch.object(
        api,
        "_request",
        return_value={"action": "assist", "reason": "ok", "target": "100%"},
    ):
        with pytest.raises(api.BackendError):
            await api.fan_plan(
                hass, "http://unused", {"assist": True, "explore": False}
            )


@pytest.mark.parametrize(
    "fan_plant,level,target",
    [
        (
            {
                "config": {"fan_min_percent": 20, "fan_max_percent": 80},
                "attrs": {
                    "fan_modes": ["auto", "10%", "20%", "40%", "60%", "80%", "100%"],
                    "fan_mode": level,
                },
            },
            level,
            target,
        )
        for level, target in [
            ("20%", "40%"),
            ("40%", "60%"),
            ("60%", "80%"),
            ("80%", None),
            ("100%", None),
            ("10%", None),
        ]
    ],
    indirect=["fan_plant"],
)
async def test_device_limits(hass, freezer, level, target, fan_plant):
    entry, writes, _, _ = fan_plant
    await stalled(hass, fan_plant, freezer)
    assert writes == (
        [("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": target})] if target else []
    )
    if target:
        await echo(hass, entry, target)
        await observe(hass, entry, freezer, 60, "21.7")
        assert writes[-1] == ("set_fan_mode", {"entity_id": CLIMATE, "fan_mode": level})


async def test_reload_can_only_restore_still_confirmed_fan(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    await assisted(hass, fan_plant, freezer)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await observe(hass, entry, freezer, 60, "21.7")
    assert writes == [UP, DOWN]
    await echo(hass, entry, "20%")
    assert "fan_owned" not in entry.runtime_data.native.data


@pytest.mark.parametrize(
    "outdoor,watts,blocked", [(None, 500, True), (7, None, True), (12, None, False)]
)
async def test_negative_assist_without_meter_or_weather(
    hass, fan_plant, freezer, outdoor, watts, blocked
):
    entry, writes, _, _ = fan_plant
    fan = entry.runtime_data.native.fan
    key = f"{CLIMATE}:20%>40%:1:24"
    fan_trials.tick(fan.ledger, dt_util.utcnow().timestamp(), key, 21.8, 500, 7)
    fan.ledger["evidence"][key]["result"] = "negative"

    def reading(hass, entity, now, kind, *args, **kwargs):
        return {"temperature": outdoor, "power": watts}.get(kind)

    with patch(
        "custom_components.climatiq.coordinator._thermal_reading", side_effect=reading
    ):
        await stalled(hass, fan_plant, freezer)
    assert writes == ([] if blocked else [UP])
    if blocked:
        assert fan.diagnostics[CLIMATE]["reason"] == "negative_trial"


async def test_lost_adjacent_level_before_assist(hass, fan_plant, freezer):
    entry, writes, requests, _ = fan_plant
    fan = entry.runtime_data.native.fan
    await refresh(hass, entry)
    for _ in range(3):
        await observe(hass, entry, freezer)
    account = fan._account

    async def lose_level(*args):
        result = await account(*args)
        state = hass.states.get(CLIMATE)
        hass.states.async_set(
            CLIMATE, "heat", {**state.attributes, "fan_modes": ["20%"]}
        )
        return result

    with patch.object(fan, "_account", side_effect=lose_level):
        await observe(hass, entry, freezer)
    assert writes == []
    assert requests == []
    assert fan.diagnostics[CLIMATE]["reason"] == "no_adjacent_level"
