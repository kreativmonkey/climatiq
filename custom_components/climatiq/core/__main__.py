"""Run one installation from JSON lines, without Home Assistant."""

import argparse
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from .controller import evaluate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="Local building checkpoint")
    path = parser.parse_args().state
    state = json.loads(path.read_text()) if path and path.exists() else {}
    for line in sys.stdin:
        if not line.strip():
            continue
        data = json.loads(line)
        result = evaluate(
            state,
            data["frame"],
            data.get("settings", {"mode": "home"}),
            data.get("slots", []),
            data.get("export_eur_kwh"),
        )
        output = json.dumps(result, allow_nan=False)
        if path:
            with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
                json.dump(state, tmp, allow_nan=False)
            Path(tmp.name).replace(path)
        print(output, flush=True)


if __name__ == "__main__":
    main()
