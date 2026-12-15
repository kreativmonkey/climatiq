"""Build a one-time, local ClimatIQ thermal import from measured observations."""

import argparse
import json
from pathlib import Path
import time

from custom_components.climatiq.learning import _references, _rows, compact_row
from custom_components.climatiq.thermal import ThermalModel, MAX_TRAIN, OPTIONAL_INPUTS
from custom_components.climatiq.thermal_store import dump_model, fingerprint


def prepare(entry, observations, now, references=None):
    """Replay chronologically, without carrying previous commands or ownership."""
    config = entry["data"]
    units = {unit["climate"]: unit for unit in config["units"]}
    if not units or set(observations) != set(units):
        raise ValueError("Provide one series per configured indoor unit")
    rooms = {}
    for entity, unit in units.items():
        series = observations[entity]
        if not isinstance(series, list) or not 1 <= len(series) <= MAX_TRAIN:
            raise ValueError("Expected 1 to 2016 observations per room")
        model = ThermalModel()
        history = []
        previous = -1
        for stamp, value, inputs in series:
            if (
                not isinstance(inputs, dict)
                or set(inputs) - {"mode", "setpoint_c", *OPTIONAL_INPUTS}
                or inputs.get("mode") not in {"heat", "off"}
                or type(stamp) not in (int, float)
                or not 0 <= stamp <= now
                or stamp // 300 <= previous
                or type(value) not in (float, int)
                or not -50 <= value <= 70
            ):
                raise ValueError("Invalid or duplicate five-minute room observation")
            for key, number in inputs.items():
                if (
                    key != "mode"
                    and number is not None
                    and (
                        type(number) not in (int, float)
                        or not -100 <= number <= 1_000_000
                    )
                ):
                    raise ValueError("Invalid measurement")
            previous = stamp // 300
            model.observe(stamp, value, inputs)
            history.append(compact_row(stamp, value, inputs))
        if not _rows(history, now):
            raise ValueError("No current data")
        rooms[entity] = {
            "model": dump_model(model),
            "history": history,
            "fingerprint": fingerprint(config, unit),
            "imported": len(history),
            "reference": _references((references or {}).get(entity, [])),
        }
    return {"schema": 1, "entry_id": entry["entry_id"], "rooms": rooms}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("entry", "observations", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--references", type=Path)
    args = parser.parse_args()
    snapshot = prepare(
        json.loads(args.entry.read_text()),
        json.loads(args.observations.read_text()),
        time.time(),
        json.loads(args.references.read_text()) if args.references else None,
    )
    raw = json.dumps(snapshot, separators=(",", ":"), allow_nan=False)
    args.output.touch(mode=0o600, exist_ok=False)
    args.output.write_text(raw)
    for name, room in snapshot["rooms"].items():
        print(
            name,
            room["imported"],
            "samples,",
            len(room["reference"]),
            "reference points",
        )
