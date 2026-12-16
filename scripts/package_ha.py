"""Stage only the files needed by each Home Assistant distribution channel."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
COMPONENT = "custom_components/climatiq"
INTEGRATION = (
    "brand/icon.png",
    "brand/icon@2x.png",
    "brand/logo.png",
    "__init__.py",
    "actions.py",
    "comfort.py",
    "thermal.py",
    "learning.py",
    "thermal_store.py",
    "quality.py",
    "learned_range.py",
    "energy_plan.py",
    "economic_slots.py",
    "economic.py",
    "planning.py",
    "monitoring.py",
    "inference.py",
    "native.py",
    "mpc.py",
    "mpc_forecast.py",
    "mpc_learning.py",
    "mpc_policy.py",
    "fan_levels.py",
    "fan_control.py",
    "fan_trials.py",
    "metrics.py",
    "performance.py",
    "services.yaml",
    "api.py",
    "config_flow.py",
    "coordinator.py",
    "sensor.py",
    "manifest.json",
    "strings.json",
    "translations/de.json",
    "translations/en.json",
    "climatiq-card.js",
    "climatiq-history.js",
    "dashboard.yaml",
)
APP = (
    "icon.png",
    "logo.png",
    "Dockerfile",
    "config.yaml",
    "server.py",
    "preview.py",
    "control.py",
    "economy.py",
    "fan.py",
    "DOCS.md",
    "defrost.py",
    "room_regulator.py",
)


def archive(destination, paths):
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as bundle:
        for target, source in paths.items():
            bundle.write(ROOT / source, target)


def main():
    DIST.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=DIST) as temp:
        staging = Path(temp)
        integration = {
            f"{COMPONENT}/{name}": f"{COMPONENT}/{name}" for name in INTEGRATION
        }
        integration["hacs.json"] = "hacs.json"
        for path in (
            "README.md",
            "docs/ac/room-card.png",
            "docs/ac/flow-card.png",
            "docs/ac/room-dialog.png",
            "docs/ac/INTEGRATION.md",
            "docs/EOS.md",
            "app/DOCS.md",
        ):
            integration[path] = path
        app = {f"climatiq/{name}": f"app/{name}" for name in APP}
        app["repository.yaml"] = "repository.yaml"
        manifest = json.loads((ROOT / COMPONENT / "manifest.json").read_text())
        if manifest["domain"] != "climatiq":
            raise ValueError("Unexpected integration domain")
        archive(staging / "climatiq-integration.zip", integration)
        archive(staging / "climatiq-app.zip", app)
        for file in staging.iterdir():
            file.replace(DIST / file.name)
            print(DIST / file.name)


if __name__ == "__main__":
    main()
