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
    "monitoring.py",
    "inference.py",
    "native.py",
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
    "DOCS.md",
    "ac_optimizer/defrost.py",
    "ac_optimizer/appdaemon_app/room_regulator.py",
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
            "docs/ac/room-dialog.png",
            "docs/ac/INTEGRATION.md",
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
        archive(
            staging / "climatiq-executor.zip",
            {
                "room_regulator.py": "app/ac_optimizer/appdaemon_app/room_regulator.py",
                "ac_optimizer_executor.py": "ac_optimizer/appdaemon_app/ac_optimizer_executor.py",
            },
        )
        for file in staging.iterdir():
            file.replace(DIST / file.name)
            print(DIST / file.name)


if __name__ == "__main__":
    main()
