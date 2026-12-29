"""Stage only the files needed by each Home Assistant distribution channel."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
COMPONENT = "custom_components/climatiq"
CORE = (
    "core/__init__.py",
    "core/__main__.py",
    "core/controller.py",
    "core/building.py",
    "core/ventilation.py",
    "core/mpc_policy.py",
    "core/selection.py",
    "core/selection_history.py",
    "core/response_score.py",
    "core/recovery_score.py",
    "core/reference.py",
    "core/reference_plant.py",
    "core/reference_report.py",
    "core/mpc_learning.py",
    "core/device_response.py",
    "core/run_response.py",
    "core/activity.py",
    "core/fan_feedback.py",
    "core/fan_response.py",
    "core/heating.py",
    "core/short_cycle.py",
    "core/occupancy.py",
)
INTEGRATION = (
    *CORE,
    "habitat.py",
    "trip.py",
    "number.py",
    "select.py",
    "datetime.py",
    "brand/icon.png",
    "brand/icon@2x.png",
    "brand/logo.png",
    "__init__.py",
    "actions.py",
    "diagnostics.py",
    "comfort.py",
    "thermal.py",
    "learning.py",
    "thermal_store.py",
    "quality.py",
    "cadence.py",
    "energy_plan.py",
    "economic_slots.py",
    "economic.py",
    "planning.py",
    "monitoring.py",
    "inference.py",
    "native.py",
    "selection.py",
    "selection_repairs.py",
    "host.py",
    "ha_host.py",
    "readings.py",
    "mpc.py",
    "run_control.py",
    "run_history.py",
    "mpc_forecast.py",
    "fan_levels.py",
    "quiet.py",
    "fan_control.py",
    "fan_trials.py",
    "metrics.py",
    "performance.py",
    "reference.py",
    "benchmark.py",
    "comfort_metrics.py",
    "services.yaml",
    "api.py",
    "config_flow.py",
    "coordinator.py",
    "cycle.py",
    "units.py",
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
    "cadence.py",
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
            "CONTRIBUTING.md",
            "docs/heating.md",
            "docs/planning.md",
            "docs/history.md",
            "docs/ac/room-card.png",
            "docs/ac/flow-card.png",
            "docs/ac/room-dialog.png",
            "docs/ac/INTEGRATION.md",
            "docs/EOS.md",
            "docs/HEATING_CORE.md",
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
        with ZipFile(
            staging / "climatiq-core.pyz", "w", compression=ZIP_DEFLATED
        ) as bundle:
            bundle.writestr("__main__.py", "from core.__main__ import main\nmain()\n")
            for name in CORE:
                bundle.write(ROOT / COMPONENT / name, name)
        for file in staging.iterdir():
            file.replace(DIST / file.name)
            print(DIST / file.name)


if __name__ == "__main__":
    main()
