"""Replay private, aligned five-minute AC Optimizer selection exports.

Run as a module in the HA test environment. Supply a sanitized ClimatIQ entry,
the legacy shadow configuration, a new output path and chronological *.json.gz
selection exports. No code, coefficients or commands from the previous
controller are loaded. Each later file supersedes overlapping timestamps.
"""

import argparse
from collections import Counter, defaultdict, deque
from datetime import datetime
import gzip
import json
from pathlib import Path
from statistics import mean
import time

from custom_components.climatiq.core import mpc_learning
from custom_components.climatiq.mpc import sources
from custom_components.climatiq.mpc_forecast import observe_power


def _mapping(entry, legacy):
    selection = legacy["experiment"]["selection"]
    source = selection["history"]
    config = entry["data"]
    sensors = {u["climate"]: u["temperature"] for u in config["units"]}
    mapping = {}
    for room, spec in selection["rooms"].items():
        for head in spec["heads"]:
            entity = source["head_entities"][head]
            if entity in mapping or sensors.get(entity) != source["room_sensors"][room]:
                raise ValueError("Room source changed or head is ambiguous")
            mapping[entity] = head, room
    if (
        not mapping
        or mapping.keys() != sensors.keys()
        or source["power_entity"] != config["power_sensor"]
        or source["outdoor_entity"] != config["outdoor_temperature"]
    ):
        raise ValueError("Measurement or head configuration changed")
    return mapping, sensors


def _value(row, column, max_minutes):
    age = row.get(column + "_age_min")
    if type(age) in (float, int) and 0 <= age <= max_minutes:
        return row.get(column)
    return None


def _unit(row, ts, key, head, room, past):
    mode = _value(row, "selection_mode_" + head, 180)
    point = _value(row, "selection_setpoint_" + head, 180)
    temperature = "selection_room_" + room
    value = _value(row, temperature, 30)
    fan = _value(row, "selection_fan_" + head, 180)
    if mode == "off" or fan == "auto":
        fan = 0
    elif isinstance(fan, str) and fan.endswith("%") and fan[:-1].isdigit():
        fan = int(fan[:-1])
    else:
        return None
    if (
        not isinstance(value, (float, int))
        or not isinstance(point, (int, float))
        or mode not in ("heat", "off")
    ):
        return None
    previous = past.get(key, value)
    return dict(
        entity=key,
        mode=mode,
        setpoint_c=point,
        fan=fan,
        room_c=value,
        trend=value - previous,
        reported_ts=ts - 60 * row[temperature + "_age_min"],
    )


def _events(record):
    for old, new in zip(record["origin"]["units"], record["actions"], strict=True):
        if old["mode"] != new["mode"]:
            yield new["mode"]
        elif new["mode"] == "heat":
            if new["fan"] and old["fan"] and new["fan"] != old["fan"]:
                yield "fan_up" if new["fan"] > old["fan"] else "fan_down"
            step = new["setpoint_c"] - old["setpoint_c"]
            if step:
                yield f"{step:+g}K"


def _errors(record, units, sensors):
    origin = record["origin"]
    prediction = record["prediction"]
    actual = {u["entity"]: u["room_c"] for u in units}
    # A shared room probe must not count twice in the aggregate score.
    by_sensor = defaultdict(list)
    for old, estimate, delta in zip(
        origin["units"], prediction["rooms_c"], record["deltas"], strict=True
    ):
        if delta is not None:
            key = old["entity"]
            by_sensor[sensors[key]].append((abs(estimate - actual[key]), abs(delta)))
    result = {}
    if by_sensor:
        result["mae_k"] = mean(
            mean(e[0] for e in errors) for errors in by_sensor.values()
        )
        result["persistence_k"] = mean(
            mean(e[1] for e in errors) for errors in by_sensor.values()
        )
    if origin["power_w"] is not None and record["power_w"] is not None:
        result["mae_w"] = abs(prediction["power_w"] - record["power_w"])
        result["persistence_w"] = abs(origin["power_w"] - record["power_w"])
    return result


def _summary(values):
    result = {"n": len(values)}
    for metric in ("mae_k", "persistence_k", "mae_w", "persistence_w"):
        entries = [v[metric] for v in values if metric in v]
        if entries:
            result[metric] = round(mean(entries), 5)
            result["n_" + metric[-1]] = len(entries)
    return result


def prepare(entry, legacy, rows, validation_from):
    """Score only future observations, always before learning their outcomes."""
    mapping, sensors = _mapping(entry, legacy)
    model, forecast = {}, {}
    past = deque(maxlen=3)
    counts, scores = Counter(), defaultdict(list)
    for ts, row in sorted(rows.items()):
        power = _value(row, "ac_power_w", 5)
        if power == "":
            power = None
        # Export bins are means for the five minutes *ending* at ts. Replay
        # at their left edge because the forecast profile integrates forward.
        observe_power(forecast, {"ts": ts - 300, "power_w": power})
        # Live metering continues through defrost, but the response model
        # must not attribute that interval or its trend to a heating action.
        if row.get("defrost_state") in ("possible", "active") or row.get(
            "defrost_active"
        ) in (True, "on"):
            mpc_learning.reset_pending(model)
            past.clear()
            continue
        previous = past[0][1] if past and past[0][0] == ts - 900 else {}
        units = [
            _unit(row, ts, key, *mapping[key], previous) for key in sorted(mapping)
        ]
        if None in units:
            mpc_learning.reset_pending(model)
            past.clear()
            continue
        for u in units:
            u["temperature"] = sensors[u["entity"]]
        past.append((ts, {u["entity"]: u["room_c"] for u in units}))
        frame = dict(
            ts=ts, power_w=power, outdoor_c=_value(row, "t_outdoor_c", 15), units=units
        )
        record = mpc_learning.observe(model, frame)
        if record:
            events = list(_events(record))
            counts.update(events)
            if record["origin"]["ts"] >= validation_from:
                errors = _errors(record, units, sensors)
                for key in {"all", *events}:
                    scores[key].append(errors)
    if not model.get("samples") or not mpc_learning.valid_state(model, mapping):
        raise ValueError("No valid joint training intervals")
    observe_power(forecast, {"ts": max(rows), "power_w": None})
    forecast.pop("sample", None)
    mpc_learning.reset_pending(model)
    report = {
        "samples": model["samples"],
        "events": dict(counts),
        "target_samples": model["target_samples"],
        "validation": {key: _summary(values) for key, values in scores.items()},
    }
    return {"model": model, "forecast": forecast}, report


def read_rows(files, now):
    rows = {}
    for path in files:
        with gzip.open(path, "rt") as source:
            for row in json.load(source):
                stamp = datetime.fromisoformat(row["interval_end_utc"])
                ts = stamp.timestamp()
                if stamp.utcoffset() is None or ts % 300 or not 0 <= ts <= now:
                    raise ValueError("Expected historical UTC five-minute boundaries")
                rows[int(ts)] = row
    if not rows:
        raise ValueError("Empty history")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("entry", "legacy", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("exports", nargs="+", type=Path)
    args = parser.parse_args()
    rows = read_rows(args.exports, time.time())
    start = max(rows) - 7 * 86400
    seed, report = prepare(
        json.loads(args.entry.read_text()),
        json.loads(args.legacy.read_text()),
        rows,
        start,
    )
    seed["sources"] = sources(json.loads(args.entry.read_text())["data"])
    raw = json.dumps(seed, allow_nan=False, separators=(",", ":"))
    args.output.touch(mode=0o600, exist_ok=False)
    args.output.write_text(raw)
    print(json.dumps(report, indent=2))
