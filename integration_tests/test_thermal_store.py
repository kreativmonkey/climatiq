"""Synthetic persistence tests: JSON only, no live HA or private replay data."""

from copy import deepcopy
import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.climatiq.thermal import (
    HORIZONS,
    INTERVAL,
    MAX_TRAIN,
    ThermalModel,
)
from custom_components.climatiq.ha_host import thermal_store as store
from custom_components.climatiq.thermal_store import (
    FORMAT_VERSION,
    MAX_AGE_SECONDS,
    dump_model,
    fingerprint,
    restore_model,
)


def learned_model(count=280):
    model = ThermalModel()
    for index in range(count):
        model.observe(
            1700000100 + index * INTERVAL,
            21 + math.sin(index / 12),
            {
                "mode": "heat",
                "setpoint_c": 22,
                "outdoor_c": 8 + math.sin(index / 18),
                "power_w": 900 + index % 20,
                "humidity_pct": 45 if index % 3 else None,
                "ventilation_flow_m3_h": 150,
                "supply_c": 18,
                "extract_c": 22,
            },
        )
    return model


@pytest.fixture(scope="module")
def learned():
    return learned_model()


def test_json_roundtrip_preserves_models_and_validation_without_pending_evidence(
    learned,
):
    payload = json.loads(json.dumps(dump_model(learned), allow_nan=False))
    restored = restore_model(payload, learned.last_observed_at + 600)
    assert dump_model(restored) == payload
    assert restored.last_observed_at == learned.last_observed_at
    for horizon in HORIZONS:
        assert list(restored.validation[horizon]) == list(learned.validation[horizon])
        assert restored.last_scored[horizon] == learned.last_scored[horizon]
        for before, after in zip(
            learned.models[horizon], restored.models[horizon], strict=True
        ):
            assert list(after.rows) == list(before.rows)
            features = before.rows[-1][0]
            assert after.predict(features) == pytest.approx(
                before.predict(features), abs=1e-8
            )
        assert not restored.pending[horizon]
    assert restored.previous is None
    assert restored.cached is None
    assert restored.issued_at is None
    assert restored.reported_at is None
    assert restored.input_signature is None
    assert restored.cached_predictions == {}
    # Snapshot content is detached from the running instance.
    payload["horizons"]["30"]["training"][0][0][1] = 9
    assert learned.models[30][1].rows[0][0][1] != 9


def test_restart_never_creates_labels_or_trends_across_downtime(learned):
    restored = restore_model(dump_model(learned), learned.last_observed_at + 1800)
    counts = {h: len(restored.models[h][0].rows) for h in HORIZONS}
    at = learned.last_observed_at + 1800
    result = restored.observe(at, 19, {})
    assert result["thermal_status"] == "observing"
    for horizon in HORIZONS:
        assert len(restored.models[horizon][0].rows) == counts[horizon]
        assert len(restored.pending[horizon]) == 1
        assert restored.pending[horizon][0].base[2] == 0  # No pre-restart trend.
    # Time must still move forward even with the transient state intentionally reset.
    fresh = restore_model(dump_model(learned), at)
    assert (
        fresh.observe(learned.last_observed_at - 1, 21, {})["thermal_status"]
        == "clock_reversed"
    )


def test_empty_and_warming_models_are_json_safe():
    for model in (ThermalModel(), learned_model(10)):
        payload = dump_model(model)
        json.dumps(payload, allow_nan=False)
        assert (
            dump_model(restore_model(payload, model.last_observed_at or 0)) == payload
        )


@pytest.mark.parametrize("age", [0, MAX_AGE_SECONDS])
def test_age_boundary_and_resave_do_not_refresh_observation_time(learned, age):
    payload = dump_model(learned)
    restored = restore_model(payload, learned.last_observed_at + age)
    assert dump_model(restored)["updated_at"] == payload["updated_at"]


@pytest.mark.parametrize(
    "now", [None, True, "1", float("nan"), float("inf"), -1, 10**400]
)
def test_invalid_now_rejected(now):
    with pytest.raises(ValueError):
        restore_model(dump_model(ThermalModel()), now)


@pytest.mark.parametrize("offset", [-0.001, MAX_AGE_SECONDS + 1])
def test_future_or_stale_snapshot_rejected(learned, offset):
    with pytest.raises(ValueError):
        restore_model(dump_model(learned), learned.last_observed_at + offset)


@pytest.mark.parametrize(
    "corruption",
    [
        "root",
        "extra_key",
        "version",
        "bool_version",
        "model_version",
        "timestamp",
        "missing_horizon",
        "extra_horizon",
        "extra_record",
        "missing_timestamp",
        "too_many_rows",
        "target_bool",
        "target_nan",
        "target_huge",
        "feature_length",
        "feature_string",
        "feature_infinity",
        "bias",
        "mode",
        "mask",
        "missing_value",
        "ventilation_mask",
        "negative_error",
        "impossible_error",
        "optional_error",
        "future_validation",
        "overlap_validation",
        "unknown_input",
        "duplicate_input",
        "reversed_inputs",
        "validation_without_training",
        "too_many_scores",
    ],
)
def test_corrupt_snapshot_rejected_before_use(learned, corruption):
    data = dump_model(learned)
    record = data["horizons"]["30"]
    row = record["training"][0]
    if corruption == "root":
        data = []
    elif corruption == "extra_key":
        data["pending"] = []
    elif corruption == "version":
        data["version"] = 999
    elif corruption == "bool_version":
        data["version"] = True
    elif corruption == "model_version":
        data["model_version"] = 999
    elif corruption == "timestamp":
        data["updated_at"] = float("nan")
    elif corruption == "missing_horizon":
        del data["horizons"]["60"]
    elif corruption == "extra_horizon":
        data["horizons"]["90"] = record
    elif corruption == "extra_record":
        record["gram"] = []
    elif corruption == "missing_timestamp":
        data["updated_at"] = None
    elif corruption == "too_many_rows":
        record["training"] = [row] * (MAX_TRAIN + 1)
    elif corruption == "target_bool":
        row[1] = True
    elif corruption == "target_nan":
        row[1] = float("nan")
    elif corruption == "target_huge":
        row[1] = 10**400
    elif corruption == "feature_length":
        row[0].pop()
    elif corruption == "feature_string":
        row[0][1] = "0"
    elif corruption == "feature_infinity":
        row[0][1] = float("inf")
    elif corruption == "bias":
        row[0][0] = 0
    elif corruption == "mode":
        row[0][3] = 0.5
    elif corruption == "mask":
        row[0][6] = 0.5
    elif corruption == "missing_value":
        row[0][5:7] = [1, 0]
    elif corruption == "ventilation_mask":
        row[0][-1] = 0
    elif corruption == "negative_error":
        record["validation"][0][1] = -1
    elif corruption == "impossible_error":
        record["validation"][0][2] = 30
    elif corruption == "optional_error":
        record["validation"][0][3] = True
    elif corruption == "future_validation":
        record["validation"][-1][0] = data["updated_at"]
    elif corruption == "overlap_validation":
        record["validation"][1][0] = record["validation"][0][0] + 1
    elif corruption == "unknown_input":
        record["validation"][0][4] = ["not_a_source"]
    elif corruption == "duplicate_input":
        record["validation"][0][4] = ["power_w", "power_w"]
    elif corruption == "reversed_inputs":
        record["validation"][0][4].reverse()
    elif corruption == "validation_without_training":
        record["training"] = []
    elif corruption == "too_many_scores":
        record["validation"] *= 100
    with pytest.raises(ValueError):
        restore_model(data, learned.last_observed_at)


def test_dump_refuses_inconsistent_model_statistics_and_parallel_rows():
    model = learned_model(70)
    model.models[30][0].gram[0][0] += 1
    with pytest.raises(ValueError):
        dump_model(model)
    model = learned_model(70)
    model.models[30][0].rows.popleft()
    with pytest.raises(ValueError):
        dump_model(model)


def mapping():
    unit = {
        "climate": "climate.room",
        "temperature": "sensor.room",
        "humidity": "sensor.rh",
    }
    data = {
        "units": [unit],
        "outdoor_temperature": "sensor.outdoor",
        "power_sensor": "sensor.power",
        "ventilation_flow": "sensor.flow",
        "supply_temperature": "sensor.supply",
        "extract_temperature": "sensor.extract",
        "temperature_unit": "°C",
        "source_units": {"sensor.flow": "m³/h", "sensor.power": "W"},
    }
    return data, unit


def test_fingerprint_binds_mappings_units_topology_but_not_labels_or_order():
    data, unit = mapping()
    original = fingerprint(data, unit)
    assert len(original) == 64
    changed = deepcopy(data)
    changed.update(name="Different label", native_control=True)
    assert fingerprint(changed, unit) == original
    for name in (
        "outdoor_temperature",
        "power_sensor",
        "ventilation_flow",
        "supply_temperature",
        "extract_temperature",
    ):
        changed = deepcopy(data)
        changed[name] = "sensor.replaced"
        assert fingerprint(changed, unit) != original
    for name in ("climate", "temperature", "humidity"):
        changed, room = mapping()
        room[name] = "climate.changed" if name == "climate" else "sensor.changed"
        assert fingerprint(changed, room) != original
    for change in ("temperature_unit", "source_units"):
        changed = deepcopy(data)
        changed[change] = (
            "°F" if change == "temperature_unit" else {"sensor.power": "kW"}
        )
        assert fingerprint(changed, unit) != original
    data["units"].append({"climate": "climate.other"})
    assert fingerprint(data, unit) != original
    with_other = fingerprint(data, unit)
    data["units"].reverse()
    assert fingerprint(data, unit) == with_other
    assert fingerprint({}, {"climate": "climate.room"})


@pytest.mark.parametrize(
    "bad",
    [None, {"climate": "sensor.wrong"}, {"climate": "climate.a", "temperature": True}],
)
def test_invalid_fingerprint_mapping_rejected(bad):
    with pytest.raises(ValueError):
        fingerprint({}, bad)


async def test_real_ha_store_private_atomic_namespace_and_roundtrip(
    hass, learned, hass_storage, tmp_path
):
    thermal = store(hass, "synthetic-entry")
    assert thermal.version == FORMAT_VERSION
    assert thermal.key == "climatiq.synthetic-entry.thermal"
    payload = dump_model(learned)
    await thermal.async_save(payload)
    loaded = await store(hass, "synthetic-entry").async_load()
    assert loaded == payload
    assert dump_model(restore_model(loaded, learned.last_observed_at + 60)) == payload
    assert await store(hass, "different-entry").async_load() is None
    from custom_components.climatiq.ha_host import controller_store

    assert await controller_store(hass, "synthetic-entry").async_load() is None
    envelope = hass_storage[thermal.key]
    assert envelope["version"] == FORMAT_VERSION
    assert envelope["key"] == thermal.key
    assert thermal._private is True
    assert thermal._atomic_writes is True
    assert thermal._serialize_in_event_loop is False
    # The HA pytest fixture mocks _async_write_data. Exercise the real lower-level
    # JSON/atomic writer too, in an isolated temp config and outside the eventloop.
    with patch.object(hass.config, "config_dir", str(tmp_path)):
        disk = store(hass, "disk-entry")
        await hass.async_add_executor_job(
            disk._write_data, {**envelope, "key": disk.key}
        )
        path = Path(disk.path)
        assert json.loads(path.read_text())["data"] == payload
        assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("entry_id", ["../escape", "", True, "a/b", "x" * 129])
async def test_store_rejects_bad_entry_identifiers(hass, entry_id):
    with pytest.raises(ValueError):
        store(hass, entry_id)
