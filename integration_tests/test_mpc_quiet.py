"""Quiet readback, arbitration and lifecycle with HA state events."""

from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from integration_tests.test_fan_native import (
    CLIMATE,
    ROOM,
    ROOM_ATTRS,
    SWITCH,
    fan_plant as fan_plant,
    observe,
    quiet_plant,
    refresh,
    stalled,
)
from integration_tests.test_mpc_live import CONFIG, meters


def plant(kind="switch", **config):
    base = quiet_plant(kind)
    return {
        "config": {**base["config"], **config},
        "attrs": {**base["attrs"], "fan_mode": "40%"},
    }


def actuator(hass, writes):
    async def record(call):
        writes.append((call.service, dict(call.data)))

    for service in ("turn_on", "turn_off"):
        hass.services.async_register("switch", service, record)
    hass.services.async_register("climate", "set_preset_mode", record)


async def report(hass, mode="heat", **attrs):
    hass.states.async_set(
        CLIMATE, mode, {**hass.states.get(CLIMATE).attributes, **attrs}
    )
    await hass.async_block_till_done()


async def echo(hass, entry, on, fan_first):
    data = entry.runtime_data.native.data
    kind = entry.data["units"][0]["quiet_control"]["kind"]
    speed = "20%" if on else "40%"

    async def toggle():
        if kind == "switch":
            hass.states.async_set(SWITCH, "on" if on else "off")
            await hass.async_block_till_done()
        else:
            await report(hass, preset_mode="silent" if on else "none")

    if fan_first:
        await report(hass, fan_mode=speed)
        assert data["pending"] and not data["paused"]
        await toggle()
    else:
        await toggle()
        await report(hass, fan_mode=speed)
    assert not data["paused"] and not data["pending"]
    assert data["observed"][CLIMATE][2] == speed
    assert data["fan_readback"][CLIMATE]["result"] == "confirmed"


@pytest.mark.parametrize("fan_plant", [plant(), plant("preset")], indirect=True)
@pytest.mark.parametrize("fan_first", [True, False])
async def test_review_quiet_reaction(hass, fan_plant, freezer, fan_first):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "off")
    for on in (True, False):
        for _ in range(6):
            await observe(hass, entry, freezer, temperature="22.2" if on else "21")
            if writes:
                break
        assert len(writes) == 1
        writes.clear()
        await echo(hass, entry, on, fan_first)
    freezer.tick(91)
    await report(hass, fan_mode="20%")
    assert CLIMATE in entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize("fan_plant", [plant()], indirect=True)
@pytest.mark.parametrize("change", [{"temperature": 23}, {"mode": "off"}])
async def test_review_quiet_manual_during_echo(hass, fan_plant, freezer, change):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "off")
    for _ in range(5):
        await observe(hass, entry, freezer, temperature="22.2")
        if writes:
            break
    await echo(hass, entry, True, False)
    await report(hass, **change)
    assert CLIMATE in entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize(
    "fan_plant", [plant(defrost_active="binary_sensor.ice")], indirect=True
)
@pytest.mark.parametrize("veto", ["too_loud", "draft", "defrost", "offline", "restart"])
async def test_review_quiet_recovery(hass, fan_plant, freezer, veto):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "on")
    await observe(hass, entry, freezer, temperature="22.2")
    if veto == "restart":
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    (sensor,) = hass.data["climatiq"]
    if veto == "offline":
        hass.states.async_set(SWITCH, "unavailable")
    elif veto == "defrost":
        hass.states.async_set("binary_sensor.ice", "on")
    elif veto != "restart":
        sensor.comfort_records.append(
            {"climate": CLIMATE, "feedback": veto, "at": dt_util.utcnow().isoformat()}
        )
    for _ in range(6):
        await observe(
            hass, entry, freezer, temperature="22.2" if veto == "restart" else "21"
        )
    assert not writes and not entry.runtime_data.native.data["paused"]
    hass.states.async_set(SWITCH, "on")
    hass.states.async_set("binary_sensor.ice", "off")
    sensor.comfort_records.clear()
    for _ in range(7):
        await observe(hass, entry, freezer)
        if writes:
            break
    assert writes == [("turn_off", {"entity_id": SWITCH})]
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done()
    await report(hass, fan_mode="60%")
    assert not entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize(
    "fan_plant",
    [{**plant(**CONFIG), "attrs": {"fan_mode": "40%", "max_temp": 24}}],
    indirect=True,
)
async def test_review_quiet_mpc_exit(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "on")
    meters(hass)
    await refresh(hass, entry)
    await observe(hass, entry, freezer)
    assert entry.runtime_data.native.mpc.diagnostics["change"] == {"quiet": False}
    assert writes == [("turn_off", {"entity_id": SWITCH})]
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done()
    await report(hass, fan_mode="60%")
    assert not entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize(
    "fan_plant", [plant(fan_start_hour=0, fan_end_hour=24)], indirect=True
)
@pytest.mark.parametrize("warm,delay", [("22.3", 3600), ("21.0", 21600)])
async def test_review_quiet_cooldown(hass, fan_plant, freezer, warm, delay):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "on")
    await stalled(hass, fan_plant, freezer)
    assert writes == [("turn_off", {"entity_id": SWITCH})]
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done()
    for _ in range(4):
        await observe(hass, entry, freezer, temperature=warm)
    assert len(writes) == 1
    assist = entry.runtime_data.native.data["fan_assists"][CLIMATE]
    assert (
        assist["retry_at"] - dt_util.parse_datetime(assist["at"]).timestamp() == delay
    )
    # Re-entry is bounded during fan hours, even for an ineffective assist.
    for _ in range(4):
        await observe(hass, entry, freezer, temperature="22.3")
    assert writes[1:] == [("turn_on", {"entity_id": SWITCH})]
    hass.states.async_set(SWITCH, "on")
    await hass.async_block_till_done()
    for _ in range(6):
        await observe(hass, entry, freezer)
    assert len(writes) == 2  # The next daytime assist still has to wait.


@pytest.mark.parametrize(
    "fan_plant", [plant(fan_start_hour=8, fan_end_hour=20)], indirect=True
)
@pytest.mark.parametrize("room", ["21.0", "22.3"])
async def test_review_quiet_at_end_of_fan_hours(hass, fan_plant, freezer, room):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    freezer.move_to(dt_util.now().replace(hour=19, minute=29))
    hass.states.async_set(ROOM, "21.0", ROOM_ATTRS)
    hass.states.async_set(SWITCH, "on")
    await stalled(hass, fan_plant, freezer)
    assert dt_util.now().strftime("%H:%M") == "19:45"
    assert writes == [("turn_off", {"entity_id": SWITCH})]
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done()
    for _ in range(4):
        await observe(hass, entry, freezer, temperature=room)
    await observe(hass, entry, freezer, temperature="22.3")
    assert dt_util.now().strftime("%H:%M") == "20:05"
    assert writes[1:] == [("turn_on", {"entity_id": SWITCH})]


@pytest.mark.parametrize(
    "fan_plant", [quiet_plant("preset"), quiet_plant("fan_mode")], indirect=True
)
async def test_review_quiet_settle_and_manual(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    for _ in range(3):
        await observe(hass, entry, freezer, temperature="22.2")
    assert not writes
    key = (
        "preset_mode"
        if entry.data["units"][0]["quiet_control"]["kind"] == "preset"
        else "fan_mode"
    )
    await report(hass, **{key: "silent"})
    assert CLIMATE in entry.runtime_data.native.data["paused"]


@pytest.mark.parametrize(
    "fan_plant", [{**plant(), "attrs": {"temperature": 22}}], indirect=True
)
async def test_review_quiet_heat_first(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "on")
    await refresh(hass, entry)
    for _ in range(3):
        await observe(hass, entry, freezer)
    with patch(
        "custom_components.climatiq.ha_host.control",
        return_value={"index": 0, "from_c": 22, "to_c": 22.5},
    ):
        await observe(hass, entry, freezer)
    assert [w[0] for w in writes] == ["set_temperature"]
    await report(hass, temperature=22.5)
    for _ in range(4):
        await observe(hass, entry, freezer)
    assert [w[0] for w in writes] == ["set_temperature", "turn_off"]


@pytest.mark.parametrize("fan_plant", [plant()], indirect=True)
async def test_review_quiet_falling_trend(hass, fan_plant, freezer):
    entry, writes, _, _ = fan_plant
    actuator(hass, writes)
    hass.states.async_set(SWITCH, "off")
    for temp in ("21.4", "21.5", "21.9", "22.3", "22.1"):
        await observe(hass, entry, freezer, temperature=temp)
    assert not writes
