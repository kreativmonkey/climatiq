"""From forecast inputs to checked HA readback, no real device or network."""

import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from app.control import control
from app.economy import economy
from custom_components.climatiq import api
from custom_components.climatiq.learning import compact_row
from custom_components.climatiq.economic import cooling_rate, economic_step_valid
from integration_tests.test_native import ATTRS, CLIMATE, ROOM, plant as plant, refresh


def test_cooling_windows():
    rows = [[300 * i, 22 - 0.02 * i, "off", 22] for i in range(37)]
    assert cooling_rate(rows) == pytest.approx(0.24)
    assert cooling_rate(
        [
            compact_row(
                at,
                t,
                {
                    "mode": mode,
                    "setpoint_c": target,
                    "hvac_action": "off",
                    "excluded": True,
                },
            )
            for at, t, mode, target in rows
        ]
    ) == pytest.approx(0.24)
    assert compact_row(500, 21, {"mode": "off", "hvac_action": "heating"})[2] is None
    assert compact_row(500, 21, {"mode": "off", "room_reported_at": 100})[2] is None
    rows[18][2] = "heat"
    assert cooling_rate(rows) is None


def test_no_arbitrary_in_band_commands():
    unit = dict(
        blocked=False,
        mode="heat",
        step_c=0.5,
        setpoint_c=22,
        device_min_c=16,
        device_max_c=30,
        min_c=21,
        max_c=23,
        samples=[[360, 21.5], [30, 21.4]],
    )
    assert economic_step_valid(unit, "advance")
    assert economic_step_valid(unit, "return")
    for args in (
        {"mode": "off"},
        {"blocked": True},
        {"step_c": 1},
        {"setpoint_c": 30},
        {"samples": [[500, 21.5], [301, 21.4]]},
        {"samples": [[50, 21.5], [0, 21.4]]},
        {"samples": [[100, 21.2], [0, 21.4]]},
        {"setpoint_c": 22.25},
    ):
        assert not economic_step_valid({**unit, **args}, "advance")


def plan(now, future):
    return {
        "generated_at": now.isoformat(),
        "sources": {"price_entity": "available", "weather_entity": "available"},
        "prices": [
            {
                "start": (now + timedelta(minutes=15 * i)).isoformat(),
                "end": (now + timedelta(minutes=15 * (i + 1))).isoformat(),
                "eur_per_kwh": 0.08 if i == 0 else future,
            }
            for i in range(10)
        ],
        "hourly_weather": [
            {"at": (now + timedelta(hours=1)).isoformat(), "temperature_c": 5}
        ],
        "current_weather_c": 5,
        "current_surplus_kw": None,
        "pv_production": [],
        "favorable_heating_windows": [],
        "reasons": [],
        "status": "ready",
    }


@pytest.mark.parametrize(
    "case",
    [
        "advance",
        "manual",
        "unavailable",
        "wrong_return",
        "disabled",
        "expensive",
        "sensor_failure",
        "outage",
        "malformed",
        "no_power",
        "stale_price",
        "overshoot",
        "unvalidated",
        "stale_room",
        "device_max",
        "comfort",
        "pause",
        "unconfirmed",
    ],
)
async def test_live_economy_path(hass, plant, freezer, case):
    entry, writes, requests = plant
    co = entry.runtime_data
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "price_entity": "sensor.price",
            "weather_entity": "weather.home",
            "power_sensor": "sensor.watts",
            "economic_control": case != "disabled",
        },
    )
    co.planning.configured = True
    price = 0.08 if case == "expensive" else 0.62
    calls = []

    async def transport(hass, url, path, payload=None, **kwargs):
        if path == "health":
            return {"service": "climatiq", "api": 1, "full_range": True}
        if path == "assess":
            return {"comfort": ["within"], "defrost_per_hour": None}
        if path == "economy":
            calls.append(payload)
            if case in ("outage", "comfort"):
                raise api.BackendError
            result = economy(payload)
            if case == "malformed":
                result["decisions"][0]["saving_eur"] = float("nan")
            return result
        assert path == "control"
        requests.append(copy.deepcopy(payload))
        result = control(payload)
        if result["command"] and (
            case == "overshoot"
            or (
                case == "wrong_return"
                and payload["units"][0].get("economic_step") == "return"
            )
        ):
            result["command"]["to_c"] += 0.5
        return result

    async def energy(config, now):
        item = plan(now, price)
        if case == "stale_price":
            item["sources"]["price_entity"] = "unavailable"
        return item

    async def thermal(*args):
        return [
            {
                "thermal_status": "observing",
                "thermal_forecast_30_c": 19.9,
                "thermal_quality": {
                    "30": {
                        "status": "warming_up"
                        if case == "unvalidated"
                        else "validated",
                        "selected_model": "baseline",
                        "mae_baseline_c": 0.1,
                    }
                },
            }
        ]

    hass.states.async_set(
        CLIMATE,
        "heat",
        {
            **ATTRS,
            "temperature": 30 if case == "device_max" else 22,
            "target_temp_step": 0.5,
        },
    )
    await hass.async_block_till_done()
    co.native.data["paused"].clear()
    co.samples[CLIMATE].clear()
    co.planning.last = None
    if case == "pause":
        co.native.data["paused"][CLIMATE] = (
            dt_util.utcnow() + timedelta(minutes=30)
        ).isoformat()
    value = 19.5 if case == "comfort" else 20.25
    hass.states.async_set(ROOM, str(value), {"unit_of_measurement": "°C"})
    if case != "no_power":
        hass.states.async_set("sensor.watts", "1500", {"unit_of_measurement": "W"})
    with (
        patch.object(api, "_request", side_effect=transport),
        patch.object(co.planning.planner, "async_plan", side_effect=energy),
        patch.object(co, "_async_thermal", side_effect=thermal),
    ):
        await refresh(hass, entry)
        freezer.tick(timedelta(seconds=125 if case != "stale_room" else 310))
        if case != "stale_room":
            hass.states.async_set(ROOM, str(value), {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        decision = co.data[0]["economic_decision"]
        if case == "comfort":
            assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
            assert "economic_step" not in requests[-1]["units"][0]
            return
        if case in (
            "disabled",
            "expensive",
            "outage",
            "malformed",
            "no_power",
            "stale_price",
            "overshoot",
            "unvalidated",
            "stale_room",
            "device_max",
            "pause",
        ):
            assert not writes
            if case == "disabled":
                assert (
                    decision["action"] == "advance" and not decision["control_enabled"]
                )
            if case == "expensive":
                assert decision["action"] == "wait"
            if case == "no_power":
                assert decision["normalized"] and decision["action"] == "hold"
            return
        assert decision["action"] == "advance"
        assert requests[-1]["units"][0]["economic_step"] == "advance"
        assert writes == [{"entity_id": CLIMATE, "temperature": 22.5}]
        if case != "unconfirmed":
            hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22.5})
            await hass.async_block_till_done()
            assert co.native.advance
        if case == "manual":
            hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 23})
        if case == "unavailable":
            hass.states.async_set(CLIMATE, "unavailable")
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=14))
        hass.states.async_set(ROOM, "20.6", {"unit_of_measurement": "°C"})
        await refresh(hass, entry)
        assert len(writes) == 1
        freezer.tick(timedelta(minutes=2))
        hass.states.async_set(
            ROOM,
            "unavailable" if case == "sensor_failure" else "20.6",
            {"unit_of_measurement": "°C"},
        )
        await refresh(hass, entry)
        if case == "advance":
            assert requests[-1]["units"][0]["economic_step"] == "return"
            assert writes[-1] == {"entity_id": CLIMATE, "temperature": 22}
            hass.states.async_set(CLIMATE, "heat", {**ATTRS, "temperature": 22})
            await hass.async_block_till_done()
            assert co.native.advance is None
            assert len(writes) == 2
        else:
            assert len(writes) == 1


def test_learning_report_cutoff_follows_the_sensor_cadence():
    inputs = {"mode": "off", "room_reported_at": 550, "room_fresh_s": 450}
    assert compact_row(1000, 21, inputs)[2] == "off"
    assert compact_row(1000, 21, {**inputs, "room_fresh_s": 300})[2] is None
