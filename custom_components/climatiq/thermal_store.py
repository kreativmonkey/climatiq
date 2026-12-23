"""Bounded JSON snapshots of observational learning, never actuator state.

dump_model/restore_model are synchronous CPU work: call them in an executor and
serialize access with observe(). One snapshot contains one room. The caller owns
the entry-level envelope and checks fingerprint(data, unit) before restoring.
Store.async_save/load own filesystem I/O; no file is accessed by the pure codec.

Version 1 stores canonical training rows and frozen out-of-sample absolute errors.
Normal-equation matrices are rebuilt, not trusted from disk. Pending forecasts,
previous measurements, cached predictions and display state never cross a restart.
"""

from collections.abc import Mapping
from hashlib import sha256
import json
import math
import re

from homeassistant.core import valid_entity_id
from homeassistant.helpers.storage import Store

from . import DOMAIN
from .thermal import (
    HORIZONS,
    INTERVAL,
    MAX_TRAIN,
    MAX_VALIDATION,
    MIN_TRAIN,
    OPTIONAL_INPUTS,
    TOLERANCE,
    ThermalModel,
)

FORMAT_VERSION = 1
MODEL_VERSION = 1  # Bump when feature meaning, scaling or model semantics change.
MAX_AGE_SECONDS = 7 * 86400
MAX_TIMESTAMP = 253402300799  # Last UTC second representable by datetime.
BASE_SIZE = 5
FEATURE_SIZE = BASE_SIZE + 2 * len(OPTIONAL_INPUTS) + 2
NORMALIZED_UNITS = {"temperature": "°C", "power": "W", "humidity": "%", "flow": "m³/h"}
SOURCES = (
    "outdoor_temperature",
    "power_sensor",
    "ventilation_flow",
    "supply_temperature",
    "extract_temperature",
)


def _require(condition, message="Invalid thermal snapshot"):
    if not condition:
        raise ValueError(message)


def _numeric(value, low, high):
    try:
        valid = (
            type(value) in (int, float)
            and math.isfinite(value)
            and low <= value <= high
        )
    except OverflowError:
        valid = False
    _require(valid)
    return float(value)


def _keys(value, keys):
    _require(type(value) is dict and value.keys() == set(keys))


def _sequence(value, maximum):
    _require(type(value) is list and len(value) <= maximum)
    return value


def _features(raw):
    _require(type(raw) is list and len(raw) == FEATURE_SIZE)
    values = tuple(_numeric(value, -10, 10) for value in raw)
    _require(values[0] == 1 and values[3] in (-1, 0, 1))
    for offset in range(BASE_SIZE, FEATURE_SIZE, 2):
        value, present = values[offset : offset + 2]
        _require(present in (0, 1) and (present == 1 or value == 0))
    ventilation = all(values[BASE_SIZE + 2 * i + 1] == 1 for i in (3, 4, 5))
    _require(values[-1] == float(ventilation))
    return values


def _available(raw):
    _sequence(raw, len(OPTIONAL_INPUTS))
    _require(all(type(name) is str and name in OPTIONAL_INPUTS for name in raw))
    _require(raw == [name for name in OPTIONAL_INPUTS if name in raw])
    return tuple(raw)


def restore_model(data, now_epoch) -> ThermalModel:
    """Restore validated learning, or raise ValueError without a partial result.

    Snapshots older than seven days or even slightly in the future are rejected.
    now_epoch is explicit so migration/replay tools can use their observation
    clock. Restoring/re-saving does not refresh the original observation time.
    """
    now = _numeric(now_epoch, 0, MAX_TIMESTAMP)
    _keys(data, ("version", "model_version", "updated_at", "horizons"))
    _require(type(data["version"]) is int and data["version"] == FORMAT_VERSION)
    _require(
        type(data["model_version"]) is int and data["model_version"] == MODEL_VERSION
    )
    updated = data["updated_at"]
    if updated is not None:
        updated = _numeric(updated, 0, now)
        _require(now - updated <= MAX_AGE_SECONDS, "Stale thermal snapshot")
    _keys(data["horizons"], (str(horizon) for horizon in HORIZONS))
    model = ThermalModel()
    for horizon in HORIZONS:
        record = data["horizons"][str(horizon)]
        _keys(record, ("training", "validation"))
        rows = _sequence(record["training"], MAX_TRAIN)
        validation = _sequence(record["validation"], MAX_VALIDATION)
        _require(updated is not None or not (rows or validation))
        _require(
            not validation or MIN_TRAIN <= len(rows) and len(validation) <= len(rows)
        )
        for row in rows:
            _require(type(row) is list and len(row) == 2)
            features = _features(row[0])
            target = _numeric(row[1], -200, 200)
            model.models[horizon][0].add(features[:BASE_SIZE], target)
            model.models[horizon][1].add(features, target)
        previous = -math.inf
        for row in validation:
            _require(type(row) is list and len(row) == 5)
            at = _numeric(row[0], 0, updated)
            _require(at + horizon * 60 - TOLERANCE <= updated)
            _require(at // INTERVAL + horizon * 60 // INTERVAL <= updated // INTERVAL)
            _require(at - previous >= horizon * 60)
            persistence = _numeric(row[1], 0, 250)
            baseline = _numeric(row[2], 0, 250)
            optional = _numeric(row[3], 0, 250) if row[3] is not None else None
            # Each model predicts a delta capped at 10 °C by ThermalModel.
            _require(abs(baseline - persistence) <= 10 + 1e-8)
            _require(optional is None or abs(optional - persistence) <= 10 + 1e-8)
            model.validation[horizon].append(
                (at, persistence, baseline, optional, _available(row[4]))
            )
            previous = at
        model.last_scored[horizon] = previous
    # Do not recreate any before/after pair or forecast across the downtime.
    model.last_observed_at = updated
    return model


def dump_model(model) -> dict:
    """Return a detached, JSON-safe snapshot; never include pending evidence.

    Reading a model while observe() mutates it is unsupported. Invalid or
    incompatible in-memory state raises ValueError instead of saving corruption.
    """
    _require(isinstance(model, ThermalModel))
    _require(
        set(model.models)
        == set(model.validation)
        == set(model.last_scored)
        == set(HORIZONS)
    )
    horizons = {}
    for horizon in HORIZONS:
        baseline, optional = model.models[horizon]
        _require(len(baseline.rows) == len(optional.rows) <= MAX_TRAIN)
        training = []
        for (base, target), (features, optional_target) in zip(
            baseline.rows, optional.rows, strict=True
        ):
            _require(
                tuple(base) == tuple(features[:BASE_SIZE]) and target == optional_target
            )
            training.append([list(features), target])
        validation = [
            list(row[:4]) + [list(row[4])] for row in model.validation[horizon]
        ]
        expected = validation[-1][0] if validation else -math.inf
        _require(model.last_scored[horizon] == expected)
        horizons[str(horizon)] = {"training": training, "validation": validation}
    result = {
        "version": FORMAT_VERSION,
        "model_version": MODEL_VERSION,
        "updated_at": model.last_observed_at,
        "horizons": horizons,
    }
    rebuilt = restore_model(
        result, model.last_observed_at if model.last_observed_at is not None else 0
    )
    # Catch divergent/corrupted sufficient statistics as well as malformed rows.
    for horizon in HORIZONS:
        for current, restored in zip(
            model.models[horizon], rebuilt.models[horizon], strict=True
        ):
            _require(
                len(current.gram) == len(restored.gram)
                and len(current.rhs) == len(restored.rhs)
            )
            for left, right in zip(current.gram, restored.gram, strict=True):
                _require(len(left) == len(right))
                _require(all(_close(a, b) for a, b in zip(left, right, strict=True)))
            _require(
                all(
                    _close(a, b) for a, b in zip(current.rhs, restored.rhs, strict=True)
                )
            )
    return result


def _close(left, right):
    _numeric(left, -1e12, 1e12)
    return math.isclose(left, right, rel_tol=1e-8, abs_tol=1e-7)


def store(hass, entry_id, *, rejected=False) -> Store:
    """Separate atomic private storage: climatiq.<entry_id>.thermal, version 1."""
    _require(
        type(entry_id) is str
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", entry_id) is not None
    )
    return Store(
        hass,
        FORMAT_VERSION,
        f"{DOMAIN}.{entry_id}.thermal" + (".rejected" if rejected else ""),
        private=True,
        atomic_writes=True,
        serialize_in_event_loop=False,
    )


def _entity(value, domain, optional=False):
    if value is None and optional:
        return None
    _require(
        type(value) is str
        and len(value) <= 255
        and valid_entity_id(value)
        and value.startswith(f"{domain}."),
        "Invalid thermal source mapping",
    )
    return value


def fingerprint(data, unit) -> str:
    """Bind learning to sources/topology and normalized model units, not labels.

    Pass entry.data and one unit. Optional data['source_units'] maps source entity
    IDs to their HA units; data['temperature_unit'] can carry HA's selected °C/°F.
    Supply those metadata when source-unit changes should invalidate a snapshot.
    Missing sensors remain supported. Name, list order and control flags do not
    affect this hash. The lifecycle owner must compare it before restore_model().
    """
    _require(isinstance(data, Mapping) and isinstance(unit, Mapping))
    climate = _entity(unit.get("climate"), "climate")
    sources = {key: _entity(data.get(key), "sensor", optional=True) for key in SOURCES}
    sources.update(
        climate=climate,
        temperature=_entity(unit.get("temperature"), "sensor", optional=True),
        humidity=_entity(unit.get("humidity"), "sensor", optional=True),
    )
    units = data.get("units", [unit])
    _require(isinstance(units, (list, tuple)) and 1 <= len(units) <= 256)
    _require(all(isinstance(item, Mapping) for item in units))
    topology = sorted(_entity(item.get("climate"), "climate") for item in units)
    _require(len(topology) == len(set(topology)) and climate in topology)
    temperature_unit = data.get("temperature_unit", "°C")
    _require(temperature_unit in ("°C", "°F", "K"))
    source_units = data.get("source_units", {})
    _require(isinstance(source_units, Mapping) and len(source_units) <= 2048)
    declared = {
        entity: source_units[entity]
        for entity in sources.values()
        if entity is not None and entity in source_units
    }
    _require(
        all(type(value) is str and 0 < len(value) <= 32 for value in declared.values())
    )
    document = {
        "model_version": MODEL_VERSION,
        "sources": sources,
        "topology": topology,
        "normalized_units": NORMALIZED_UNITS,
        "temperature_unit": temperature_unit,
        "source_units": declared,
    }
    return sha256(
        json.dumps(
            document,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
