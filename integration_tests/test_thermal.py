"""Synthetic, offline verification of observational forecasts and HA isolation."""

from copy import deepcopy
from datetime import timedelta
import json
import random
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq.coordinator import ClimatIQCoordinator
from custom_components.climatiq.cycle import _thermal_reading
from custom_components.climatiq.ha_host import HomeAssistantHost
from custom_components.climatiq.thermal import (
    HORIZONS,
    INTERVAL,
    MAX_TRAIN,
    MAX_VALIDATION,
    MIN_TRAIN,
    MIN_VALIDATION,
    OPTIONAL_INPUTS,
    ThermalModel,
)


def optional_model():
    rng = random.Random(7)
    disturbances = [rng.uniform(-1, 1) for _ in range(800)]
    model = ThermalModel()
    for index in range(780):
        model.observe(
            index * INTERVAL,
            20 + 2 * disturbances[max(0, index - 12)],
            {
                "supply_c": 20 + 20 * disturbances[index],
                "room_reported_at": index * INTERVAL,
            },
        )
    assert model.cached["thermal_quality"]["60"]["selected_model"] == "optional"
    return model


@pytest.mark.parametrize("held", [False, True])
def test_optional_outage_invalidates_cached_selection_without_training(held):
    model = optional_model()
    original = deepcopy(model.cached)
    pending = list(model.pending[60])
    trained = len(model.models[60][0].rows)
    at = 779 * INTERVAL + (90 if held else 30)
    result = model.observe(
        at,
        None if held else 20,
        {
            "supply_c": None,
            "room_reported_at": 779 * INTERVAL,
            "hold_last_forecast": held,
        },
    )
    assert result["thermal_optional_inputs"] == []
    assert result["thermal_quality"]["60"]["selected_model"] != "optional"
    assert list(model.pending[60]) == pending
    assert len(model.models[60][0].rows) == trained
    if held:
        assert result["thermal_observed_at"] == original["thermal_observed_at"]
        assert model.cached == original


def test_optional_quality_cannot_transfer_to_a_different_signal_mix():
    model = optional_model()
    result = model.observe(780 * INTERVAL, 20, {"outdoor_c": 5})
    quality = result["thermal_quality"]["60"]
    assert result["thermal_optional_inputs"] == ["outdoor_c"]
    assert quality["selected_model"] != "optional"
    assert quality["validation_samples"] >= MIN_VALIDATION
    assert quality["optional_validation_samples"] == 0
    assert quality["mae_optional_c"] is None


def test_optional_return_during_hold_cannot_resurrect_invalidated_forecast():
    model = optional_model()
    restored_inputs = dict(
        zip(
            ("mode", "setpoint_c", *OPTIONAL_INPUTS), model.input_signature, strict=True
        )
    )
    origin = model.pending[60][0]
    issued = model.issued_at
    model.observe(issued + 90, None, {"hold_last_forecast": True})
    restored_inputs["hold_last_forecast"] = True
    result = model.observe(issued + 120, None, restored_inputs)
    assert result["thermal_quality"]["60"]["selected_model"] != "optional"
    assert model.pending[60][0] is origin
    assert model.issued_at == issued


def test_optional_failure_does_not_prevent_baseline_validation():
    model = ThermalModel()
    for _, optional in model.models.values():
        optional.predict = lambda features: None
    for index in range(360):
        result = model.observe(index * INTERVAL, 20 + index * 0.002, {})
    for quality in result["thermal_quality"].values():
        assert quality["selected_model"] == "baseline"
        assert quality["validation_samples"] >= MIN_VALIDATION
        assert quality["optional_validation_samples"] == 0


def test_selection_compares_only_currently_usable_predictions():
    model = optional_model()
    # Optional is useful against persistence, even when today's baseline cannot predict.
    model.validation[60].clear()
    for index in range(MIN_VALIDATION):
        model.validation[60].append((index * 3600, 3.0, 0.5, 1.0, ("supply_c",)))
    quality = model._quality(60, None, 21, ["supply_c"])
    assert quality["selected_model"] == "optional"


def test_changed_device_inputs_refresh_display_but_keep_the_frozen_origin():
    model = ThermalModel()
    model.observe(17, 20, {"mode": "heat", "setpoint_c": 23, "room_reported_at": 17})
    origin = model.pending[30][0]
    result = model.observe(
        47, 20, {"mode": "off", "setpoint_c": 21, "room_reported_at": 17}
    )
    assert result["thermal_observed_at"] == "1970-01-01T00:00:47+00:00"
    assert model.pending[30][0] is origin


def test_optional_selection_uses_paired_errors_from_the_current_signal_mix():
    model = ThermalModel()
    for index in range(MIN_VALIDATION):
        model.validation[30].append((index * 1800, 3.0, 0.1, 0.01, ("supply_c",)))
    for index in range(MIN_VALIDATION - 1):
        model.validation[30].append(
            ((index + MIN_VALIDATION) * 1800, 3.0, 2.0, 1.5, ("outdoor_c",))
        )
    assert model._quality(30, 21, 21, ["outdoor_c"])["selected_model"] != "optional"
    model.validation[30].append((24 * 1800, 3.0, 2.0, 1.5, ("outdoor_c",)))
    quality = model._quality(30, 21, 21, ["outdoor_c"])
    assert quality["selected_model"] == "optional"
    assert quality["optional_validation_samples"] == MIN_VALIDATION
    assert quality["mae_optional_baseline_c"] == 2
    assert quality["mae_optional_persistence_c"] == 3
    assert quality["optional_gain_vs_baseline"] == 0.25


def test_changed_device_mode_during_missing_room_falls_back_without_extending_hold():
    model = ThermalModel()
    for index in range(360):
        model.observe(index * INTERVAL, 20 + index * 0.002, {"mode": "heat"})
    assert model.cached["thermal_quality"]["60"]["selected_model"] == "baseline"
    issued = model.issued_at
    pending = list(model.pending[60])
    result = model.observe(
        issued + 90, None, {"mode": "off", "hold_last_forecast": True}
    )
    assert result["thermal_quality"]["60"]["selected_model"] == "persistence"
    assert result["thermal_forecast_60_c"] == round(20 + 359 * 0.002, 3)
    assert model.issued_at == issued
    assert list(model.pending[60]) == pending
    assert (
        model.observe(issued + 301, None, {"mode": "off", "hold_last_forecast": True})[
            "thermal_forecast_60_c"
        ]
        is None
    )


def test_oversized_optional_number_does_not_break_other_inputs():
    result = ThermalModel().observe(0, 21, {"power_w": 10**400, "humidity_pct": 45})
    assert result["thermal_optional_inputs"] == ["humidity_pct"]
    assert result["thermal_forecast_60_c"] == 21


@pytest.mark.parametrize("delay", [60, 61])
def test_late_target_observation_never_fills_an_unobserved_label(delay):
    model = ThermalModel()
    model.observe(0, 20, {})
    model.observe(1800 + delay, 21, {})
    assert len(model.models[30][0].rows) == (1 if delay == 60 else 0)
    assert model.pending[30][0].at == 1800 + delay


def test_cold_start_and_constant_temperature_use_persistence():
    model = ThermalModel()
    for index in range(260):
        result = model.observe(index * INTERVAL, 21.5, {})
    assert result["thermal_forecast_30_c"] == 21.5
    assert result["thermal_forecast_60_c"] == 21.5
    for quality in result["thermal_quality"].values():
        assert quality["status"] == "validated"
        assert quality["selected_model"] == "persistence"
        assert quality["mae_persistence_c"] == 0
        assert quality["skill_optional_vs_persistence"] is None
    json.dumps(result, allow_nan=False)


def test_baseline_learns_a_synthetic_temperature_trend():
    model = ThermalModel()
    for index in range(360):
        result = model.observe(index * INTERVAL, 20 + index * 0.002, {})
    for horizon in HORIZONS:
        quality = result["thermal_quality"][str(horizon)]
        assert quality["selected_model"] == "baseline"
        assert quality["mae_baseline_c"] < quality["mae_persistence_c"] * 0.5
        assert result[f"thermal_forecast_{horizon}_c"] > 20 + 359 * 0.002


def test_optional_inputs_must_beat_both_temporal_baselines():
    # A synthetic supply-temperature disturbance reaches the room after one hour.
    rng = random.Random(7)
    disturbances = [rng.uniform(-1, 1) for _ in range(800)]
    model = ThermalModel()
    for index in range(780):
        temperature = 20 + 2 * disturbances[max(0, index - 12)]
        result = model.observe(
            index * INTERVAL,
            temperature,
            {
                "supply_c": 20 + 20 * disturbances[index],
            },
        )
    quality = result["thermal_quality"]["60"]
    assert quality["selected_model"] == "optional"
    assert quality["mae_optional_c"] < quality["mae_baseline_c"] * 0.5
    assert quality["mae_optional_c"] < quality["mae_persistence_c"] * 0.5
    assert quality["optional_gain_vs_baseline"] > 0.5
    for horizon, rows in model.validation.items():
        assert all(
            right[0] - left[0] >= horizon * 60
            for left, right in zip(rows, list(rows)[1:])
        )
    # The same learned instance must still work when its optional source disappears.
    result = model.observe(780 * INTERVAL, 20, {})
    assert result["thermal_quality"]["60"]["selected_model"] != "optional"


def test_training_only_uses_mature_labels_and_frozen_predictions():
    model = ThermalModel()
    for index in range(6):
        model.observe(index * INTERVAL, 20, {})
    assert len(model.models[30][0].rows) == 0
    model.observe(6 * INTERVAL, 20, {})
    assert len(model.models[30][0].rows) == 1
    assert len(model.models[60][0].rows) == 0
    for index in range(7, 160):
        result = model.observe(index * INTERVAL, 20 + index * 0.001, {})
    frozen = deepcopy(result)
    for index in range(160, 173):
        model.observe(index * INTERVAL, 27, {})
    assert result == frozen  # Future outcomes cannot rewrite earlier predictions.
    assert model.validation[60][-1][1] > 6


@pytest.mark.parametrize("missing", OPTIONAL_INPUTS)
def test_optional_sources_fail_independently(missing):
    inputs = {
        "outdoor_c": 5,
        "power_w": 1200,
        "humidity_pct": 45,
        "ventilation_flow_m3_h": 150,
        "supply_c": 18,
        "extract_c": 22,
    }
    inputs[missing] = None
    result = ThermalModel().observe(0, 21, inputs)
    assert set(result["thermal_optional_inputs"]) == set(OPTIONAL_INPUTS) - {missing}
    assert result["thermal_forecast_60_c"] == 21


def test_missing_room_and_time_gaps_preserve_history_without_backfill():
    model = ThermalModel()
    for index in range(10):
        model.observe(index * INTERVAL, 21, {})
    trained = len(model.models[30][0].rows)
    result = model.observe(10 * INTERVAL, None, {})
    assert result["thermal_status"] == "missing_temperature"
    assert result["thermal_forecast_30_c"] is None
    model.observe(11 * INTERVAL, 22, {})
    # Origin 4 lost its endpoint at bin 10; origin 5 still matures at bin 11.
    assert len(model.models[30][0].rows) == trained + 1
    model.observe(40 * INTERVAL, 23, {})
    assert len(model.models[30][0].rows) == trained + 1
    # Duplicate polls do not manufacture observations or training labels.
    cached = model.observe(40 * INTERVAL + 30, 23.1, {})
    assert cached is model.cached
    assert len(model.pending[30]) == 1


def test_real_thirty_second_polls_with_jitter_do_not_drift():
    rng = random.Random(12)
    model = ThermalModel()
    at = 17.0
    bins = set()
    # Forty-eight hours of real poll times, not pre-resampled five-minute data.
    while at < 48 * 3600:
        result = model.observe(at, 20 + at / 3600 * 0.002, {})
        bins.add(int(at // INTERVAL))
        at += 30 + rng.uniform(-5, 5)
    for horizon in HORIZONS:
        expected = len(bins) - horizon * 60 // INTERVAL
        assert len(model.models[horizon][0].rows) == expected
        assert result["thermal_quality"][str(horizon)]["validation_samples"] >= 12
        rows = list(model.validation[horizon])
        assert all(
            right[0] - left[0] >= horizon * 60 for left, right in zip(rows, rows[1:])
        )
    assert result["thermal_quality"]["60"]["mae_baseline_c"] < 0.002


def test_observation_bins_never_backdate_or_generate_missed_forecasts():
    model = ThermalModel()
    result = model.observe(1230, 20, {})
    assert result["thermal_observed_at"] == "1970-01-01T00:20:30+00:00"
    model.observe(3901, 21, {})
    assert len(model.models[30][0].rows) == 0
    assert [origin.at for origin in model.pending[30]] == [3901]
    assert [origin.at for origin in model.pending[60]] == [1230, 3901]
    assert model.cached["thermal_observed_at"] == "1970-01-01T01:05:01+00:00"


def test_short_outage_keeps_trained_models_quality_and_pending_forecasts():
    model = ThermalModel()
    for index in range(250):
        model.observe(index * INTERVAL + 5, 20, {})
    trained = len(model.models[60][0].rows)
    scores = list(model.validation[60])
    pending = list(model.pending[60])
    model.observe(249 * INTERVAL + 35, None, {})
    model.observe(249 * INTERVAL + 65, None, {})
    assert len(model.models[60][0].rows) == trained
    assert list(model.validation[60]) == scores
    assert list(model.pending[60]) == pending
    model.observe(250 * INTERVAL + 8, 20, {})
    assert len(model.models[60][0].rows) == trained + 1


@pytest.mark.parametrize("report_interval", [180, 300])
def test_normal_three_to_five_minute_reporting_keeps_forecasts_visible(report_interval):
    model = ThermalModel()
    latest = 0
    held = 0
    for at in range(0, 3600, 30):
        if at % report_interval == 0:
            latest = at
        fresh = at - latest <= 60
        before = len(model.models[30][0].rows)
        result = model.observe(
            at,
            21 if fresh else None,
            {
                "hold_last_forecast": not fresh and at - latest <= 300,
                "room_reported_at": latest,
            },
        )
        assert result["thermal_forecast_30_c"] == 21
        assert result["thermal_forecast_60_c"] == 21
        if not fresh:
            held += 1
            assert result["thermal_status"] == "held"
            assert len(model.models[30][0].rows) == before
            assert result["thermal_observed_at"] == model.cached["thermal_observed_at"]
    assert held > 0


def test_held_forecast_expires_after_five_minutes_and_does_not_train():
    model = ThermalModel()
    original = model.observe(17, 21, {})
    pending = list(model.pending[30])
    for age in (90, 180, 270, 300):
        result = model.observe(17 + age, None, {"hold_last_forecast": True})
        assert result["thermal_status"] == "held"
        assert result["thermal_observed_at"] == original["thermal_observed_at"]
        assert list(model.pending[30]) == pending
        assert not model.models[30][0].rows
    expired = model.observe(318, None, {"hold_last_forecast": True})
    assert expired["thermal_forecast_30_c"] is None
    assert expired["thermal_status"] == "missing_temperature"


def test_new_report_updates_display_without_changing_frozen_training_origin():
    model = ThermalModel()
    model.observe(17, 20, {"room_reported_at": 17})
    first = model.pending[30][0]
    result = model.observe(197, 21, {"room_reported_at": 197})
    assert result["thermal_forecast_30_c"] == 21
    assert result["thermal_observed_at"] == "1970-01-01T00:03:17+00:00"
    assert list(model.pending[30]) == [first]
    assert not model.models[30][0].rows
    model.observe(1817, 22, {"room_reported_at": 1817})
    assert model.models[30][0].rows[0][1] == 2  # 22 minus original 20, not display 21.


def test_rolling_training_and_validation_are_bounded():
    with (
        patch("custom_components.climatiq.thermal.MAX_TRAIN", 60),
        patch("custom_components.climatiq.thermal.MAX_VALIDATION", 14),
    ):
        model = ThermalModel()
        for index in range(330):
            result = model.observe(index * INTERVAL, 20 + index * 0.001, {})
    for horizon in HORIZONS:
        assert len(model.models[horizon][0].rows) == 60
        assert len(model.validation[horizon]) == 14
        assert len(model.pending[horizon]) <= horizon * 60 // INTERVAL
    assert result["thermal_quality"]["60"]["mae_baseline_c"] < 0.02
    assert MIN_TRAIN < MAX_TRAIN
    assert MAX_VALIDATION >= 14


def make_coordinator(hass, **options):
    entry = MockConfigEntry(
        domain="climatiq",
        data={
            "name": "Synthetic",
            "url": "http://backend.invalid",
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "units": [
                {
                    "climate": "climate.one",
                    "temperature": "sensor.one",
                    "min_c": 20,
                    "max_c": 24,
                },
                {
                    "climate": "climate.two",
                    "temperature": "sensor.two",
                    "min_c": 20,
                    "max_c": 24,
                },
            ],
            **options,
        },
    )
    entry.add_to_hass(hass)
    for name in ("one", "two"):
        hass.states.async_set(f"climate.{name}", "heat", {"temperature": 22})
        hass.states.async_set(f"sensor.{name}", "21", {"unit_of_measurement": "°C"})
    return ClimatIQCoordinator(hass, entry)


async def test_real_ha_conversion_freshness_and_independent_inputs(hass):
    for entity, value, unit in (
        ("sensor.flow", "0.05", "m³/s"),
        ("sensor.power", "1.25", "kW"),
        ("sensor.temperature", "68", "°F"),
        ("sensor.humidity", "45", "%"),
    ):
        hass.states.async_set(entity, value, {"unit_of_measurement": unit})
    now = dt_util.utcnow()
    assert _thermal_reading(
        HomeAssistantHost(hass, None), "sensor.flow", now, "flow"
    ) == pytest.approx(180)
    assert (
        _thermal_reading(HomeAssistantHost(hass, None), "sensor.power", now, "power")
        == 1250
    )
    assert (
        _thermal_reading(
            HomeAssistantHost(hass, None), "sensor.temperature", now, "temperature"
        )
        == 20
    )
    assert (
        _thermal_reading(
            HomeAssistantHost(hass, None), "sensor.humidity", now, "humidity"
        )
        == 45
    )
    assert (
        _thermal_reading(
            HomeAssistantHost(hass, None),
            "sensor.flow",
            now + timedelta(minutes=11),
            "flow",
        )
        is None
    )
    hass.states.async_set("sensor.flow", "unavailable")
    assert (
        _thermal_reading(
            HomeAssistantHost(hass, None), "sensor.flow", dt_util.utcnow(), "flow"
        )
        is None
    )
    assert (
        _thermal_reading(
            HomeAssistantHost(hass, None), "sensor.power", dt_util.utcnow(), "power"
        )
        == 1250
    )


@pytest.mark.parametrize("bad_state", ["unknown", "unavailable"])
async def test_coordinator_holds_valid_stale_sensor_but_not_unavailable(
    hass, bad_state
):
    coordinator = make_coordinator(hass)
    now = dt_util.utcnow()
    original = (await coordinator._async_thermal(coordinator.config_entry.data, now))[0]
    for age in (90, 180, 270, 299):
        held = (
            await coordinator._async_thermal(
                coordinator.config_entry.data, now + timedelta(seconds=age)
            )
        )[0]
        assert held["thermal_status"] == "held"
        assert held["thermal_observed_at"] == original["thermal_observed_at"]
        assert held["thermal_forecast_30_c"] == original["thermal_forecast_30_c"]
        assert len(coordinator.thermal_models["climate.one"].pending[30]) == 1
    expired = (
        await coordinator._async_thermal(
            coordinator.config_entry.data, now + timedelta(seconds=301)
        )
    )[0]
    assert expired["thermal_status"] == "missing_temperature"
    hass.states.async_set("sensor.one", bad_state, {"unit_of_measurement": "°C"})
    failed = (
        await coordinator._async_thermal(
            coordinator.config_entry.data, dt_util.utcnow()
        )
    )[0]
    assert failed["thermal_forecast_30_c"] is None
    assert failed["thermal_status"] == "missing_temperature"


async def test_coordinator_forecasts_off_loop_without_changing_backend_payload(hass):
    coordinator = make_coordinator(
        hass, ventilation_flow="sensor.flow", power_sensor="sensor.power"
    )
    hass.states.async_set("sensor.flow", "180", {"unit_of_measurement": "m³/h"})
    hass.states.async_set("sensor.power", "1.2", {"unit_of_measurement": "kW"})
    event_thread = threading.get_ident()
    observe = coordinator.thermal_models["climate.one"].observe

    def worker(*args):
        assert threading.get_ident() != event_thread
        assert args[2]["ventilation_flow_m3_h"] == 180
        assert args[2]["power_w"] == 1200
        return observe(*args)

    with (
        patch.object(
            coordinator.thermal_models["climate.one"], "observe", side_effect=worker
        ),
        patch(
            "custom_components.climatiq.ha_host.assess",
            new_callable=AsyncMock,
            return_value=(["within", "within"], None),
        ) as backend,
        patch.object(type(hass.services), "async_call") as writes,
    ):
        result = await coordinator._async_update_data()
        writes.assert_not_called()
    assert result[0]["thermal_forecast_30_c"] == 21
    assert result[1]["thermal_forecast_60_c"] == 21
    assert result[0]["comfort"] == "within"
    payload = backend.call_args.args[2]
    assert set(payload) == {"outdoor_c", "humidity_pct", "units"}
    assert set(payload["units"][0]) == {"room_c", "min_c", "max_c"}


async def test_forecast_failures_cannot_fail_control_or_other_rooms(hass):
    coordinator = make_coordinator(hass)
    coordinator.native = SimpleNamespace(
        snapshot=lambda: {}, cycle=AsyncMock(), status=lambda climate: ("running", None)
    )
    with (
        patch(
            "custom_components.climatiq.ha_host.assess",
            new_callable=AsyncMock,
            return_value=(["within", "within"], None),
        ),
        patch.object(
            coordinator.thermal_models["climate.one"],
            "observe",
            side_effect=RuntimeError("synthetic failure"),
        ),
    ):
        result = await coordinator._async_update_data()
    assert result[0]["comfort"] == "within"
    assert result[0]["thermal_status"] == "error"
    assert result[1]["thermal_status"] == "observing"
    coordinator.native.cycle.assert_awaited_once()
    assert all(room["automation_state"] == "running" for room in result)
    with (
        patch(
            "custom_components.climatiq.ha_host.assess",
            new_callable=AsyncMock,
            return_value=(["within", "within"], None),
        ),
        patch.object(
            coordinator, "_async_thermal", side_effect=RuntimeError("snapshot failure")
        ),
    ):
        result = await coordinator._async_update_data()
    assert all(
        room["comfort"] == "within" and room["thermal_status"] == "error"
        for room in result
    )
    with (
        patch(
            "custom_components.climatiq.ha_host.assess",
            new_callable=AsyncMock,
            return_value=(["within", "within"], None),
        ),
        patch.object(coordinator, "_async_thermal", return_value=[None, None]),
    ):
        result = await coordinator._async_update_data()
    assert all(
        room["comfort"] == "within" and room["thermal_status"] == "error"
        for room in result
    )


@pytest.mark.parametrize("missing", OPTIONAL_INPUTS)
async def test_coordinator_optional_sensor_outages_are_independent(hass, missing):
    sources = {
        "outdoor_c": ("sensor.outdoor", "5", "°C", "outdoor_temperature"),
        "power_w": ("sensor.power", "1.2", "kW", "power_sensor"),
        "humidity_pct": ("sensor.humidity", "45", "%", None),
        "ventilation_flow_m3_h": ("sensor.flow", "180", "m³/h", "ventilation_flow"),
        "supply_c": ("sensor.supply", "18", "°C", "supply_temperature"),
        "extract_c": ("sensor.extract", "22", "°C", "extract_temperature"),
    }
    config = {key: entity for entity, _, _, key in sources.values() if key}
    coordinator = make_coordinator(hass, **config)
    coordinator.config_entry.data["units"][0]["humidity"] = "sensor.humidity"
    for name, (entity, value, unit, _) in sources.items():
        hass.states.async_set(
            entity,
            "unavailable" if name == missing else value,
            {"unit_of_measurement": unit},
        )
    result = await coordinator._async_thermal(
        coordinator.config_entry.data, dt_util.utcnow()
    )
    assert set(result[0]["thermal_optional_inputs"]) == set(OPTIONAL_INPUTS) - {missing}
    assert result[0]["thermal_status"] == "observing"
