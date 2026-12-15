"""Exercise both built archives in a temporary Home Assistant, without real devices."""

import asyncio
from pathlib import Path
import sys
import tempfile
import threading
from zipfile import ZipFile

import aiohttp

from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.components.marketplace.repositories.integration import (
    _check_loadable_manifest,
)
from homeassistant.helpers import frame

DIST = Path(__file__).resolve().parents[1] / "dist"


async def exercise(config_dir, backend):
    hass = core.HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    frame.async_setup(hass)
    hass.config.skip_pip = True
    config = {
        "homeassistant": {
            "time_zone": "UTC",
            "country": "DE",
            "unit_system": "metric",
            "latitude": 50.0,
            "longitude": 8.0,
            "elevation": 100,
        },
        "http": {"server_host": "127.0.0.1", "server_port": 18173},
        "frontend": {},
    }
    assert await bootstrap.async_from_config_dict(config, hass)
    await hass.async_start()
    try:
        hass.states.async_set(
            "climate.test",
            "heat",
            {
                "current_temperature": 21,
                "temperature": 22,
                "min_temp": 16,
                "max_temp": 30,
                "target_temp_step": 0.5,
            },
        )
        for sensor, kind, value, unit in (
            ("outdoor", "temperature", "3", "°C"),
            ("relative", "humidity", "90", "%"),
        ):
            hass.states.async_set(
                f"sensor.{sensor}",
                value,
                {"device_class": kind, "unit_of_measurement": unit},
            )
        flow = hass.config_entries.flow
        result = await flow.async_init(
            "climatiq", context={"source": config_entries.SOURCE_USER}
        )
        assert result["step_id"] == "user"
        result = await flow.async_configure(
            result["flow_id"],
            {
                "name": "Test",
                "url": backend,
                "climate": ["climate.test"],
                "enable_preview": True,
                "outdoor_temperature": "sensor.outdoor",
                "outdoor_humidity": "sensor.relative",
            },
        )
        assert result["step_id"] == "room", result.get("errors")
        result = await flow.async_configure(
            result["flow_id"], {"min_c": 20, "max_c": 22}
        )
        await hass.async_block_till_done()
        assert result["result"].state is config_entries.ConfigEntryState.LOADED
        module = Path(sys.modules["custom_components.climatiq"].__file__)
        assert module.is_relative_to(config_dir)
        (sensor,) = [
            state
            for state in hass.states.async_all("sensor")
            if "climatiq_system" in state.attributes
        ]
        assert (
            sensor.state == "within" and sensor.attributes["defrost_per_hour"] == 0.145
        )
        assert sensor.attributes["preview_c"] is not None, sensor
        assert sensor.attributes["automation_state"] == "disconnected"
        await hass.services.async_call(
            "climatiq",
            "feedback",
            {"entity_id": sensor.entity_id, "feedback": "too_loud"},
            blocking=True,
        )
        assert hass.states.get("climate.test").attributes["temperature"] == 22
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "http://127.0.0.1:18173/climatiq/climatiq-card.js"
            ) as response:
                assert (
                    response.status == 200
                    and "ll-strategy-dashboard-climatiq" in await response.text()
                )
        assert await hass.config_entries.async_unload(result["result"].entry_id)
        history_file = (
            config_dir / ".storage" / f"climatiq.{result['result'].entry_id}.feedback"
        )
        assert history_file.is_file()
        await hass.config_entries.async_remove(result["result"].entry_id)
        await hass.async_block_till_done()
        assert not history_file.exists()
        print("OK: config flow, HTTP assessment, sensor, card resource and unload")
    finally:
        await hass.async_stop()


def main():
    with tempfile.TemporaryDirectory() as temp:
        config_dir = Path(temp)
        for archive in ["climatiq-integration.zip", "climatiq-app.zip"]:
            with ZipFile(DIST / archive) as bundle:
                bundle.extractall(config_dir)
        sys.path.insert(0, str(config_dir / "climatiq"))
        _check_loadable_manifest(
            config_dir / "custom_components" / "climatiq", "climatiq"
        )
        import server

        with server.Server(("127.0.0.1", 0), server.Handler) as httpd:
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(
                    exercise(config_dir, f"http://127.0.0.1:{httpd.server_port}")
                )
            finally:
                httpd.shutdown()
                thread.join()


if __name__ == "__main__":
    main()
