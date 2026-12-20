"""Paired meter windows, frozen predictions, independent thermostat and HA wiring."""

from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq.core.reference import ReferenceRun
from custom_components.climatiq.core import reference_plant
from custom_components.climatiq.reference import tariff
from integration_tests.test_mpc_reference_plant import _unit
from integration_tests.test_fan_native import (
    ROOM,
    CLIMATE,
    ROOM_ATTRS,
    GATE,
    observe,
    refresh,
    fan_plant as fan_plant,
)
from integration_tests.test_mpc_live import CONFIG, meters

START = 1800000000
COUNTER = "sensor.actual_heating"
NATIVE = {
    "attrs": {"temperature": 22},
    "config": {
        **CONFIG,
        "energy_sensor": COUNTER,
        "fan_control": False,
        "fixed_eur_kwh": 0.30,
    },
}


def sample(seconds, **fields):
    ts = START + seconds
    return dict(
        ts=ts,
        power_w=400,
        power_fresh=True,
        outdoor_c=6,
        units=[_unit(reported_ts=ts, **fields)],
    )


def trial(model, frame, previous):
    probe = frame["units"][0]["temperature"]
    return dict(
        next={"simulated": True},
        reference_w=600,
        predicted_w=400,
        supported=True,
        predicted_rooms={probe: 21.5},
        reference_rooms={probe: 21.9},
    )


def test_quarters_freeze_predictions_and_reanchor_hourly():
    run = ReferenceRun()
    branch = []

    def record(*args):
        branch.append(args[-1])
        return trial(*args)

    with patch.object(reference_plant, "forecast", side_effect=record):
        for i in range(0, 3601, 30):
            # One reading every 5 minutes. Offset reports test interpolation.
            stamp = (i + 60) // 300 * 300 - 60
            run.observe(
                {}, sample(i), (START + stamp, 100 + stamp / 9000), (0.32, 0.2, 0.07)
            )
            if i == 900:
                assert not run.rows and run.waiting
                assert run.summary(START + i)["savings_kwh"] is None
        assert branch == [None, *[{"simulated": True}] * 3, None]
        assert len(run.rows) == 3
        row = run.rows[0]
        assert row["actual_kwh"] == pytest.approx(0.10)
        assert row["reference_kwh"] == pytest.approx(0.15)
        assert row["actual_eur"] == pytest.approx(0.05 * 0.07 + 0.05 * 0.32)
        assert row["reference_eur"] == pytest.approx(0.05 * 0.07 + 0.1 * 0.32)
        assert row["room_error_k"] == 0
        assert run.summary(START + 3600)["status"] == "low_coverage"


@pytest.mark.parametrize(
    "event", ["reset", "gap", "frozen", "comfort", "stale_meter", "duplicate"]
)
def test_bad_quarters_never_count(event):
    run = ReferenceRun()
    for i in range(0, 901, 30):
        if event == "gap" and 100 < i < 450:
            continue
        frame = sample(i)
        meter = START + i, 100 + i / 9000
        if i == 450:
            if event == "reset":
                meter = START + i, 0
            if event == "stale_meter":
                meter = START - 700, 100
            if event == "comfort":
                frame["units"][0]["min_c"] = 20
            if event == "duplicate":
                meter = START + i - 30, 150
        if event == "frozen":
            frame["units"][0]["reported_ts"] = START
        run.observe({}, frame, meter)
    assert not run.rows


def test_identical_settings_cannot_create_projected_savings():
    frame = sample(0, room_c=22, mode="heat", setpoint_c=22, fan=40)
    before = deepcopy(frame)
    run = ReferenceRun()
    run.observe({}, frame, (START, 100))
    summary = run.summary(START)
    assert summary["next_reference_w"] == summary["next_predicted_w"]
    assert summary["savings_kwh"] is None and not summary["next_supported"]
    assert before == frame


def test_common_tariff_inputs_and_missing_prices():
    now = dt_util.utcnow()
    assert tariff({}, {"fixed_eur_kwh": 0.30}, now) == (0.30, 0, 0)
    config = {"price_entity": "sensor.price", "fixed_eur_kwh": 0.30}
    assert tariff({}, config, now) is None
    data = dict(
        generated_at=now.isoformat(),
        sources={"price_entity": "available", "pv_entity": "available"},
        prices=[dict(start=now, end=now + timedelta(minutes=30), eur_per_kwh=-0.05)],
    )
    assert tariff(data, config, now) == (-0.05, 0, 0)
    config.update(pv_entity="sensor.pv", base_load_kw=0.3, export_eur_kwh=0.08)
    assert tariff(data, config, now) is None
    data["pv_production"] = [dict(at=now, production_kw=1.3)]
    assert tariff(data, config, now) == (-0.05, 1, 0.08)


def update(hass, seconds):
    meters(hass)
    hass.states.async_set(
        COUNTER,
        str(10000 + seconds / 9),
        {
            "device_class": "energy",
            "state_class": "total_increasing",
            "unit_of_measurement": "Wh",
        },
    )


def status(hass):
    return next(
        s
        for s in hass.states.async_all("sensor")
        if s.attributes.get("climatiq_metric") == "reference_status"
    )


@pytest.mark.parametrize("fan_plant", [NATIVE], indirect=True)
async def test_live_quarter_persists_but_no_pending_after_reload(
    hass, fan_plant, freezer
):
    entry, writes, *_ = fan_plant
    freezer.tick(timedelta(seconds=30))
    update(hass, 0)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    with (
        patch.object(reference_plant, "forecast", side_effect=trial),
        patch("custom_components.climatiq.core.mpc_policy.plan", return_value={}),
    ):
        await refresh(hass, entry)
        assert status(hass).attributes["tracking"] == "observing"
        for t in range(60, 901, 60):
            freezer.tick(timedelta(seconds=60))
            update(hass, t)
            await observe(hass, entry, freezer, 0, "22.0")
        state = status(hass)
        assert state.state == "low_coverage", state
        assert state.attributes["samples"] == 1
        assert state.attributes["actual_kwh"] == pytest.approx(0.10)
        assert state.attributes["reference_kwh"] == pytest.approx(0.15)
        assert state.attributes["savings_eur"] is None
        assert not writes
        await hass.config_entries.async_reload(entry.entry_id)
        assert status(hass).attributes["samples"] == 1
        assert not entry.runtime_data.reference.run.pending
        hass.states.async_set(GATE, "off")
        await refresh(hass, entry)
        assert status(hass).attributes["tracking"] == "unavailable"
        assert not writes


@pytest.mark.parametrize("fan_plant", [NATIVE], indirect=True)
async def test_simulation_failure_does_not_stop_mpc(hass, fan_plant, freezer):
    entry, writes, *_ = fan_plant
    freezer.tick(timedelta(seconds=30))
    update(hass, 0)
    hass.states.async_set(ROOM, "22.0", ROOM_ATTRS)
    with patch.object(reference_plant, "forecast", side_effect=ValueError("test")):
        await refresh(hass, entry)
    assert status(hass).attributes["tracking"] == "error"
    assert entry.runtime_data.native.mpc.diagnostics["status"] == "active"
    assert not writes


def test_fractional_origin_quarterly_meter_and_boundary_band_change():
    run = ReferenceRun()
    with patch.object(reference_plant, "forecast", side_effect=trial):
        for i in range(0, 901, 30):
            ts = i + 0.125
            frame = sample(ts, min_c=21 if i < 900 else 20)
            stamp = START + 0.125 + (i // 900) * 900
            run.observe({}, frame, (stamp, 100 + (i // 900) * 0.1))
    assert run.rows[0]["actual_kwh"] == pytest.approx(0.1)
    assert run.rows[0]["start"] == START + 0.125
    assert run.depth == 1


def test_closing_meter_arrives_during_handover():
    run = ReferenceRun()
    with patch.object(reference_plant, "forecast", side_effect=trial):
        for i in range(0, 901, 30):
            run.observe({}, sample(i), (START + i - 30, 100 + i / 9000))
    assert run.waiting and not run.rows
    run.interrupt(START + 930, (START + 900, 100 + 930 / 9000))
    assert not run.waiting and not run.pending
    assert run.rows[0]["actual_kwh"] == pytest.approx(0.1)


def test_device_with_only_named_modes_uses_native_encoding():
    unit = _unit(fan_levels=[], fan=0)
    result = reference_plant.forecast({}, dict(units=[unit], outdoor_c=6, power_w=400))
    assert result["actions"][0]["fan"] == 0


@pytest.mark.parametrize(
    "fan_plant",
    [{"config": {**CONFIG, "energy_sensor": COUNTER}, "attrs": {"fan_mode": "40%"}}],
    indirect=True,
)
async def test_normal_automatic_command_preserves_active_window(
    hass, fan_plant, freezer
):
    entry, writes, *_ = fan_plant
    freezer.tick(timedelta(seconds=30))
    update(hass, 0)
    hass.states.async_set(ROOM, "22.11", ROOM_ATTRS)
    await refresh(hass, entry)
    start = status(hass).attributes["interval_start"]
    for _ in range(4):
        await observe(hass, entry, freezer, 60, "22.22")
        if writes:
            break
    expected = [("set_temperature", {"entity_id": CLIMATE, "temperature": 23.5})]
    assert writes == expected
    assert entry.runtime_data.native.data["pending"]
    assert status(hass).attributes["interval_start"] == start
    attrs = hass.states.get(CLIMATE).attributes
    hass.states.async_set(CLIMATE, "heat", {**attrs, "temperature": 23.5})
    await hass.async_block_till_done()
    await observe(hass, entry, freezer, 30, "22.22")
    assert status(hass).attributes["interval_start"] == start
    assert not entry.runtime_data.native.data["pending"]
    hass.states.async_set(CLIMATE, "heat", {**attrs, "temperature": 24})
    await hass.async_block_till_done()
    await observe(hass, entry, freezer, 30, "22.22")
    assert status(hass).attributes["tracking"] == "unavailable"
    assert writes == expected
