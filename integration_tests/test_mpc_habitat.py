"""Production adapter, standalone surface, and decisions across the return time."""

from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq.core.controller import evaluate
from custom_components.climatiq.economic_slots import slots
from integration_tests.test_fan_native import (
    ROOM,
    ROOM_ATTRS,
    fan_plant as fan_plant,
    refresh,
    GATE,
)
from integration_tests.test_mpc_trip import change

PROFILE = {"loss_per_h": 0.04, "heat_k_h": 2, "confidence": 0.95, "samples": 120}
NOW = 1_800_000_000


def example(ts=NOW):
    return dict(
        ts=ts,
        outdoor_c=2,
        power_w=None,
        units=[
            dict(
                entity="radiator",
                temperature=ROOM,
                kind="radiator",
                mode="heat",
                room_c=21,
                reported_ts=ts,
                min_c=21,
                max_c=23,
                setpoint_c=21,
                valve_pct=37,
            )
        ],
    )


def test_standalone_without_home_assistant(tmp_path):
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-S", "-m", "core", "--state", str(tmp_path / "state")]

    def run(ts):
        result = subprocess.run(
            command,
            cwd=root / "custom_components/climatiq",
            input=json.dumps({"frame": example(ts), "settings": {"mode": "away"}})
            + "\n",
            text=True,
            capture_output=True,
            check=True,
        )
        return json.loads(result.stdout)[0]

    assert run(NOW)["occupancy_plan"]["reason"] == "cold_start"
    output = run(NOW + 900)
    assert output["building_model"]["samples"] == 1
    assert output["building_model"]["delivered_k_h"] > 0
    assert output["occupancy_plan"]["min_c"] == 21


def test_recovery_cannot_slide_and_cancellation_drops_reservations():
    state = {}
    settings = {"mode": "vacation", "return_ts": NOW + 8 * 3600}
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: PROFILE},
    ):
        plan = evaluate(state, example(), settings)[0]["occupancy_plan"]
        assert plan["min_c"] < 21 and plan["resume_ts"] > NOW
        resume = plan["resume_ts"]
        at = evaluate(state, example(resume), settings)[0]["occupancy_plan"]
        assert at["min_c"] == 21 and at["reason"] == "recover_now"
        later = evaluate(state, example(resume + 30), settings)[0]["occupancy_plan"]
        assert later["min_c"] == 21
        assert (
            evaluate(state, example(resume + 60), {"mode": "home"})[0][
                "occupancy_plan"
            ]["min_c"]
            == 21
        )
        assert "recovery" not in state


def test_weather_can_extend_to_second_day_without_changing_short_mpc():
    now = dt_util.utcnow()
    data = {"fixed_eur_kwh": 0.30, "weather_entity": "weather.home"}
    plan = {
        "generated_at": now.isoformat(),
        "sources": {"weather_entity": "available"},
        "hourly_weather": [
            dict(at=(now + timedelta(hours=32)).isoformat(), temperature_c=-5)
        ],
    }
    assert len(slots(plan, data, now)) == 8
    extended = slots(plan, data, now, horizon=10000)
    assert len(extended) == 192
    assert extended[128]["outdoor_c"] == -5


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {"fan_control": False, "outdoor_temperature": "sensor.external"}}],
    indirect=True,
)
async def test_real_trip_changes_only_transient_control_bounds(
    hass, fan_plant, freezer
):
    entry, writes, *_ = fan_plant
    original = deepcopy(dict(entry.data))
    hass.states.async_set(ROOM, "21.6", ROOM_ATTRS)
    hass.states.async_set("sensor.external", "4", ROOM_ATTRS)
    hass.states.async_set(GATE, "off")
    await refresh(hass, entry)
    c = entry.runtime_data
    before = c.native.snapshot()
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: PROFILE},
    ):
        await change(hass, entry, "return_ts", dt_util.utcnow() + timedelta(hours=8))
        await change(hass, entry, "mode", "vacation")
        await refresh(hass, entry)
        assert before != c.native.snapshot()
        room = c.data[0]
        assert 18 <= room["min_c"] < room["max_c"] < 21.5
        assert room["occupancy_plan"]["mode"] == "vacation"
        assert room["occupancy_plan"]["home_min_c"] == 21.5
        assert room["occupancy_plan"]["resume_ts"] > dt_util.utcnow().timestamp()
        assert entry.data == original and not writes
        await change(hass, entry, "mode", "home")
        await refresh(hass, entry)
        assert c.data[0]["min_c"] == 21.5 and c.data[0]["max_c"] == 22.5
        assert not writes
    await c.habitat.save()
    assert (await c.habitat.store.async_load())["state"]["homes"][ROOM]
    await hass.config_entries.async_reload(entry.entry_id)
    assert ROOM in entry.runtime_data.habitat.state["homes"] and not writes


@pytest.mark.parametrize("trained", [True, False])
def test_atomic_shared_probe_limits(trained):
    f = example()
    f["units"].append(dict(f["units"][0], entity="second", min_c=19, max_c=22))
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: PROFILE} if trained else {},
    ):
        plans = [
            row["occupancy_plan"]
            for row in evaluate(
                {}, f, {"mode": "vacation", "return_ts": NOW + 8 * 3600, "floor_c": 20}
            )
        ]
        assert [(p["min_c"], p["max_c"]) for p in plans] == [(21, 23), (19, 22)]


def test_recovery_capacity_excludes_unavailable_and_second_idle_head():
    f = example()
    f["units"][0].update(mode="off", available=True)
    f["units"].append(dict(f["units"][0], entity="second"))
    profile = evaluate({}, f, {})[0]["building_model"]
    assert profile["heat_k_h"] == 2 and profile["recovery_k_h"] == 1
    f["units"][0]["mode"] = "heat"
    f["units"][1]["available"] = False
    assert evaluate({}, f, {})[0]["building_model"]["recovery_k_h"] == 1


def test_recovery_reserves_all_relay_steps_and_aligns_band_to_device():
    f = example()
    f["units"][0].update(step_c=1, device_min_c=16, device_max_c=30, mode="off")
    f["units"].append(
        dict(f["units"][0], temperature="bedroom", entity="second", step_c=0.5)
    )
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: PROFILE, "bedroom": PROFILE},
    ):
        rows = evaluate({}, f, {"mode": "vacation", "return_ts": NOW + 24 * 3600})
        trip = rows[0]["occupancy_plan"]
        assert trip["min_c"] == 18 and trip["max_c"] == 19
        best = trip["options"][trip["selected"]]
        assert trip["resume_ts"] == NOW + 3600 * best["resume_h"] - 11 * 900
        assert rows[1]["occupancy_plan"]["max_c"] == 18.5


def test_quality_limits_depth_and_warmup():
    f = example()
    q = {
        "60": dict(samples=36, mae_c=0.1, persistence_mae_c=0.2),
        "1440": dict(samples=40, mae_c=2, persistence_mae_c=0.5),
    }
    with patch(
        "custom_components.climatiq.core.building.profiles",
        return_value={ROOM: dict(PROFILE, quality=q)},
    ):
        plan = evaluate({}, f, {"mode": "vacation", "return_ts": NOW + 48 * 3600})[0][
            "occupancy_plan"
        ]
        assert plan["min_c"] >= 20
        q["60"]["mae_c"] = 0.5
        assert (
            evaluate({}, f, {"mode": "away"})[0]["occupancy_plan"]["reason"]
            == "forecast_error"
        )
