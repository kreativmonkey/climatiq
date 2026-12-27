"""Optional fan feedback through HA: trials, neutrality and configuration."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.climatiq.core import fan_feedback as ff
from custom_components.climatiq.core import fan_response as fr

from integration_tests.test_fan_native import (
    CLIMATE,
    DOWN,
    GATE,
    ROOM,
    ROOM_ATTRS,
    UP,
    echo,
    fan_plant as fan_plant,
    refresh,
)
from integration_tests.test_mpc_fan_live import TRIAL, WIDE
from integration_tests.test_mpc_live import meters

FEEDBACK = "sensor.synthetic_fan_vibration"
FEEDBACK_ATTRS = {"unit_of_measurement": "m/s²", "state_class": "measurement"}
WITH_FEEDBACK = {
    **TRIAL,
    # Delivery is judged only while the unit reports active heating.
    "attrs": {**TRIAL["attrs"], "hvac_action": "heating"},
    "config": {
        **TRIAL["config"],
        "units": [
            {"climate": CLIMATE, "temperature": ROOM, "fan_feedback": FEEDBACK, **WIDE}
        ],
    },
}
# Calibrated plateaus of a vibration sensor (m/s²), as measured in a living room.
OFF, LOW, HIGH_20, HIGH_40 = 0.53, 1.6, 2.3, 2.6


def learned_vibration(start):
    """Feedback learned over earlier days: off, 20 % (low/high demand), 40 %."""
    state, t, k = {}, start, 0
    for _ in range(3):
        for mode, level, plateaus in (
            ("off", 0, (OFF,)),
            ("heat", 40, (HIGH_40,)),
            ("heat", 20, (LOW, HIGH_20)),
        ):
            command = t
            for plateau in plateaus:
                for _ in range(40):
                    t += 30
                    k += 1
                    value = plateau + 0.02 * ((k * 7919) % 11 - 5) / 5
                    ff.observe(
                        state,
                        CLIMATE,
                        source=FEEDBACK,
                        value=f"{value:.3f}",
                        reported_ts=t,
                        now_ts=t + 1,
                        mode=mode,
                        level=level,
                        command_ts=command,
                        context=None if mode == "off" else "active",
                    )
    return state


def learned_echo(start):
    """A KNX-like speed report that repeats every command within a second."""
    state, t = {}, start
    # Ends at 20 %, the level the unit reports at setup.
    for k in range(9):
        level = (20, 40)[k % 2]
        ff.observe(
            state,
            CLIMATE,
            source=FEEDBACK,
            value=f"SPEED {level // 20}",
            reported_ts=t + 0.5,
            now_ts=t + 30,
            mode="heat",
            level=level,
            command_ts=t,
        )
        t += 900
    return state


async def observe(hass, entry, freezer, seconds, room, feedback):
    """One cycle with fresh room, device, gate and feedback reports."""
    freezer.tick(timedelta(seconds=seconds))
    meters(hass)
    hass.states.async_set(ROOM, room, ROOM_ATTRS)
    state = hass.states.get(CLIMATE)
    hass.states.async_set(CLIMATE, state.state, dict(state.attributes))
    hass.states.async_set(GATE, "on")
    if feedback is not None:
        hass.states.async_set(FEEDBACK, feedback, FEEDBACK_ATTRS)
    await hass.async_block_till_done()
    await refresh(hass, entry)


async def run_trial(hass, entry, freezer, writes, baseline, probe, on_echo=None):
    """Run one MPC fan trial. ``probe``: feedback while the fan is raised.

    ``on_echo``: feedback reported at the very moment the unit confirms a fan
    level, instead of periodic reports (an on-change echo).
    """
    mpc = entry.runtime_data.native.mpc
    meters(hass)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    await refresh(hass, entry)
    started = None
    for _ in range(30):
        await observe(hass, entry, freezer, 120, "22.0", baseline)
        if fr.locked(mpc.fan_response, CLIMATE) and started is None:
            started = len(writes)
        if writes[-1:] == [UP]:
            break
    assert started is not None and writes[started:] == [UP]
    await echo(hass, entry, "40%")
    if on_echo:
        hass.states.async_set(FEEDBACK, on_echo["40%"], FEEDBACK_ATTRS)
    for _ in range(16):
        await observe(hass, entry, freezer, 120, "22.1", probe)
        if writes[-1:] == [DOWN]:
            break
    assert writes[started:] == [UP, DOWN]
    await echo(hass, entry, "20%")
    if on_echo:
        hass.states.async_set(FEEDBACK, on_echo["20%"], FEEDBACK_ATTRS)
    await observe(hass, entry, freezer, 60, "22.1", baseline)
    assert not fr.locked(mpc.fan_response, CLIMATE)
    return mpc.fan_response[CLIMATE]["last"]


def inject(entry, state):
    entry.runtime_data.native.mpc.fan_feedback = state


@pytest.mark.parametrize("fan_plant", [WITH_FEEDBACK], indirect=True)
async def test_trial_not_counted_when_feedback_shows_no_delivery(
    hass, fan_plant, freezer
):
    entry, writes, _, _ = fan_plant
    inject(entry, learned_vibration(dt_util.utcnow().timestamp() - 20000))
    # The fan keeps its 20 % signature although 40 % is confirmed by the unit.
    last = await run_trial(hass, entry, freezer, writes, "2.0", "2.0")
    mpc = entry.runtime_data.native.mpc
    assert last["outcome"] == "not_delivered" and last["reason"] == "fan_feedback"
    assert last["delivery"][1] > last["delivery"][0]
    assert not mpc.fan_response[CLIMATE]["results"]
    (sensor,) = hass.data["climatiq"]
    attrs = hass.states.get(sensor.entity_id).attributes["fan_feedback"]
    assert attrs["entity"] == FEEDBACK and attrs["status"] == "measured"
    assert attrs["commanded"] == 20 and "delivered" in attrs
    assert {"20", "40", "off"} <= set(attrs["signatures"])
    await mpc.save()
    saved = await mpc.store.async_load()
    assert saved["fan_feedback"] == mpc.fan_feedback
    assert ff.valid_state(saved["fan_feedback"])


@pytest.mark.parametrize("fan_plant", [WITH_FEEDBACK], indirect=True)
async def test_trial_counted_when_feedback_confirms_delivery(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    inject(entry, learned_vibration(dt_util.utcnow().timestamp() - 20000))
    last = await run_trial(hass, entry, freezer, writes, "2.0", str(HIGH_40))
    mpc = entry.runtime_data.native.mpc
    assert last["outcome"] == "completed" and last["delivered"] is True
    assert mpc.fan_response[CLIMATE]["results"]["20>40"]
    # The judged fan state reached device_response as activity evidence only.
    activity = mpc.device_response[CLIMATE]["activity"]
    assert activity["active"] > 0
    assert mpc.diagnostics["fan_response"][CLIMATE]["last"]["delivered"] is True


@pytest.mark.parametrize("fan_plant", [WITH_FEEDBACK], indirect=True)
async def test_echo_feedback_gives_no_delivery_evidence(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    inject(entry, learned_echo(dt_util.utcnow().timestamp() - 20000))
    mpc = entry.runtime_data.native.mpc
    hass.states.async_set(FEEDBACK, "SPEED 1", FEEDBACK_ATTRS)
    # The echo reports the raise at once; the trial runs as without feedback.
    last = await run_trial(
        hass,
        entry,
        freezer,
        writes,
        None,
        None,
        on_echo={"40%": "SPEED 2", "20%": "SPEED 1"},
    )
    assert last["outcome"] == "completed" and "delivered" not in last
    assert mpc.feedback[CLIMATE]["status"] == "echo"
    assert mpc.feedback[CLIMATE]["delivered"] is None


@pytest.mark.parametrize("fan_plant", [WITH_FEEDBACK], indirect=True)
async def test_echo_is_learned_through_decide(hass, fan_plant, freezer):
    """Nothing injected: a KNX-like report of each fan change becomes an echo."""
    entry, _, _, _ = fan_plant
    mpc = entry.runtime_data.native.mpc
    hass.states.async_set(FEEDBACK, "SPEED 1", FEEDBACK_ATTRS)
    await observe(hass, entry, freezer, 60, "22.0", None)
    for k in range(8):
        mode = ("40%", "20%")[k % 2]
        # Some time after the last look the unit confirms the setting and the
        # bus repeats it at once: the lag counts from the unit's report.
        freezer.tick(timedelta(seconds=30))
        await echo(hass, entry, mode)
        hass.states.async_set(FEEDBACK, f"SPEED {k % 2 and 1 or 2}", FEEDBACK_ATTRS)
        for _ in range(4):
            await observe(hass, entry, freezer, 120, "22.0", None)
    judged = mpc.feedback[CLIMATE]
    assert judged["status"] == "echo", (judged, mpc.fan_feedback[CLIMATE]["echo"])
    assert judged["delivered"] is None and judged["acknowledged"] is True
    # The measured lag is from the unit's own report of the new setting.
    assert all(lag == 0 for _, lag, _ in mpc.fan_feedback[CLIMATE]["echo"])


@pytest.mark.parametrize("fan_plant", [WITH_FEEDBACK], indirect=True)
async def test_unavailable_feedback_is_treated_as_no_feedback(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    inject(entry, learned_vibration(dt_util.utcnow().timestamp() - 20000))
    hass.states.async_set(FEEDBACK, "unavailable")
    last = await run_trial(hass, entry, freezer, writes, "unavailable", "unavailable")
    mpc = entry.runtime_data.native.mpc
    assert last["outcome"] == "completed" and "delivered" not in last
    assert mpc.feedback[CLIMATE]["status"] == "unavailable"


@pytest.mark.parametrize("fan_plant", [TRIAL], indirect=True)
async def test_no_feedback_configured_behaves_exactly_as_before(
    hass, fan_plant, freezer
):
    """Neutral: an unconfigured or unavailable feedback changes no decision."""
    from custom_components.climatiq.mpc import PredictiveControl

    entry, writes, _, _ = fan_plant
    native = entry.runtime_data.native
    original = PredictiveControl.decide
    compared = []

    async def twice(self, units, command, priority):
        keep = ("native", "hass", "config", "store", "_profile_lock")
        before = {k: deepcopy(v) for k, v in vars(self).items() if k not in keep}
        plain = native.units
        outcomes = []
        # The unconfigured run comes last: its state carries on.
        for configured in (True, False):
            for k, v in deepcopy(before).items():
                setattr(self, k, v)
            native.units = (
                [{**u, "fan_feedback": FEEDBACK} for u in plain]
                if configured
                else plain
            )
            selection = await original(
                self, deepcopy(units), deepcopy(command), priority
            )
            outcomes.append(
                (
                    selection,
                    deepcopy(self.rollout and self.rollout[1]),
                    deepcopy(self.fan_response),
                    deepcopy(self.device_response),
                    self.fan_action,
                )
            )
        native.units = plain
        assert outcomes[0] == outcomes[1]
        compared.append(outcomes[1])
        return selection

    with patch.object(PredictiveControl, "decide", twice):
        # The feedback entity does not exist: no feedback.
        for _ in range(30):
            await observe(hass, entry, freezer, 120, "22.0", None)
            if writes:
                break
    assert any(c[0] for c in compared) or writes
    mpc = native.mpc
    assert mpc.fan_feedback == {} and mpc.feedback == {}
    (sensor,) = hass.data["climatiq"]
    assert "fan_feedback" not in hass.states.get(sensor.entity_id).attributes
    assert all("fan_active" not in u for u in mpc.reference_frame["units"])
    await mpc.save()
    assert "fan_feedback" not in await mpc.store.async_load()


@pytest.mark.parametrize(
    "feedback",
    [
        ("sensor.puck_rms", "1.05", {"unit_of_measurement": "m/s²"}),
        ("sensor.knx_fan_speed", "SPEED 2", {}),
    ],
)
async def test_config_flow_accepts_numeric_and_text_feedback(
    hass, enable_custom_integrations, aioclient_mock, feedback
):
    entity, value, attrs = feedback
    url = "http://local-climatiq:8099"
    hass.states.async_set("climate.one", "heat", {"current_temperature": 21})
    hass.states.async_set(
        "sensor.room",
        "21",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    hass.states.async_set(entity, value, attrs)
    aioclient_mock.get(url + "/v1/health", json={"service": "climatiq", "api": 1})
    aioclient_mock.post(
        url + "/v1/assess", json={"comfort": ["within"], "defrost_per_hour": None}
    )
    result = await hass.config_entries.flow.async_init(
        "climatiq", context={"source": config_entries.SOURCE_USER}
    )
    flow = result["flow_id"]
    result = await hass.config_entries.flow.async_configure(
        flow, {"url": url, "name": "Test", "climate": ["climate.one"]}
    )
    assert result["step_id"] == "room"
    assert "fan_feedback" in result["data_schema"].schema
    limits = {"min_c": 20, "max_c": 23, "temperature": "sensor.room"}
    # The room sensor itself is no fan feedback.
    result = await hass.config_entries.flow.async_configure(
        flow, {**limits, "fan_feedback": "sensor.room"}
    )
    assert result["errors"] == {"fan_feedback": "invalid_fan_feedback"}
    result = await hass.config_entries.flow.async_configure(
        flow, {**limits, "fan_feedback": entity}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data["units"][0]["fan_feedback"] == entity
