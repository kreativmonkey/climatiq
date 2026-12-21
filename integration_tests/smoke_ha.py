"""Exercise both built archives in a temporary Home Assistant, without real devices."""

import asyncio
from hashlib import sha256
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import threading
from zipfile import ZipFile

import aiohttp

from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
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
                "supported_features": 1,
                "min_temp": 16,
                "max_temp": 30,
                "target_temp_step": 0.5,
            },
        )
        for sensor, kind, value, unit in (
            ("room", "temperature", "19", "°C"),
            ("outdoor", "temperature", "3", "°C"),
            ("relative", "humidity", "90", "%"),
            ("power", "power", "345", "W"),
            ("flow", "volume_flow_rate", "125", "m³/h"),
            ("supply", "temperature", "17", "°C"),
            ("extract", "temperature", "21", "°C"),
        ):
            hass.states.async_set(
                f"sensor.{sensor}",
                value,
                {"device_class": kind, "unit_of_measurement": unit},
            )
        hass.states.async_set(
            "sensor.counter",
            "100.5",
            {
                "device_class": "energy",
                "unit_of_measurement": "kWh",
                "state_class": "total_increasing",
            },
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
                "power_sensor": "sensor.power",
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
        (activity,) = [
            item
            for item in hass.states.async_all("sensor")
            if item.attributes.get("climatiq_metric") == "plant_activity"
        ]
        assert activity.state == "uncertain"
        assert activity.attributes["expected_defrost_next_hour"] is None
        await hass.services.async_call(
            "climatiq",
            "feedback",
            {"entity_id": sensor.entity_id, "feedback": "too_loud"},
            blocking=True,
        )
        assert hass.states.get("climate.test").attributes["temperature"] == 22
        async with aiohttp.ClientSession() as session:
            resources = [
                url
                for url in hass.data[DATA_EXTRA_MODULE_URL].urls
                if url.startswith("/climatiq/")
            ]
            expected = {
                "/climatiq/climatiq-card.js": b"ll-strategy-dashboard-climatiq",
                "/climatiq/climatiq-history.js": b"climatiq-history-card",
            }
            assert sorted(url.partition("?")[0] for url in resources) == sorted(
                expected
            )
            for url in resources:
                path, _, query = url.partition("?")
                async with session.get(f"http://127.0.0.1:18173{url}") as response:
                    body = await response.read()
                    assert response.status == 200 and expected[path] in body
                    assert query == f"v={sha256(body).hexdigest()[:16]}"
        await exercise_control(hass, result["result"], backend, sensor.entity_id)
        assert await hass.config_entries.async_unload(result["result"].entry_id)
        history_file = (
            config_dir / ".storage" / f"climatiq.{result['result'].entry_id}.feedback"
        )
        assert history_file.is_file()
        await hass.config_entries.async_remove(result["result"].entry_id)
        await hass.async_block_till_done()
        assert not history_file.exists()
        print(
            "OK: config flow, HTTP assessment, sensor, both card resources and unload"
        )
    finally:
        await hass.async_stop()


async def exercise_control(hass, entry, backend, sensor_id):
    """Run the packaged app over HTTP and a simulated HA climate service."""
    writes = []

    def report(target):
        attrs = dict(hass.states.get("climate.test").attributes)
        hass.states.async_set("climate.test", "heat", {**attrs, "temperature": target})

    async def apply(call):
        writes.append(dict(call.data))
        report(call.data["temperature"])

    hass.services.async_register("climate", "set_temperature", apply)
    flow = hass.config_entries.flow
    shadow = await flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    key = shadow["flow_id"]
    await flow.async_configure(
        key, {"url": backend, "name": "Shadow", "shadow_control": True}
    )
    end = await flow.async_configure(
        key,
        {
            "temperature": "sensor.room",
            "min_c": 20,
            "max_c": 23,
            "step_override_c": "auto",
            "setpoint_margin_c": 1,
        },
    )
    assert end["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.native is None
    samples = coordinator.samples["climate.test"]
    samples.appendleft((samples[-1][0] - timedelta(minutes=2), 19.0))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    attrs = hass.states.get(sensor_id).attributes
    assert attrs["shadow_state"] == "proposed" and attrs["shadow_setpoint_c"] == 22.5
    assert not writes
    print("OK: shadow planner proposed 22.5 without writing")
    report(23)
    await hass.async_block_till_done()
    await coordinator.async_refresh()
    assert coordinator.guard.supported is True
    assert hass.states.get(sensor_id).attributes["shadow_setpoint_c"] is None
    # Simulate the passage of a stable interval on a fake device.
    guard = coordinator.guard
    settings, start, last = guard.windows["climate.test"]
    guard.windows["climate.test"] = settings, start - timedelta(minutes=16), last
    samples.appendleft((samples[-1][0] - timedelta(minutes=6), 19.0))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    attrs = hass.states.get(sensor_id).attributes
    assert attrs["setpoint_margin_status"] == "ready", attrs
    assert attrs["shadow_setpoint_c"] == 23.5 and attrs["max_c"] == 23
    assert not writes
    print(
        "OK: AC-22 extended shadow step over HTTP without changing room limits or writing"
    )
    report(22)
    await hass.async_block_till_done()
    result = await flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    key = result["flow_id"]
    result = await flow.async_configure(
        key,
        {
            "url": backend,
            "name": "Test",
            "native_control": True,
            "observations": {
                "ventilation_flow": "sensor.flow",
                "supply_temperature": "sensor.supply",
                "extract_temperature": "sensor.extract",
            },
            "power_sensor": "sensor.power",
            "energy_sensor": "sensor.counter",
            "outdoor_temperature": "sensor.outdoor",
        },
    )
    assert result["step_id"] == "room", result
    result = await flow.async_configure(
        key,
        {
            "temperature": "sensor.room",
            "min_c": 20,
            "max_c": 23,
            "setpoint_margin_c": 0,
        },
    )
    assert result["step_id"] == "native_confirm", result
    result = await flow.async_configure(
        key, {"confirm_other_controllers_disabled": True}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.LOADED and not writes
    coordinator = entry.runtime_data
    samples = coordinator.samples["climate.test"]
    samples.appendleft((samples[-1][0] - timedelta(minutes=2), 19.0))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert writes == [{"entity_id": "climate.test", "temperature": 22.5}], writes
    assert hass.states.get(sensor_id).attributes["automation_state"] == "active"
    report(23)
    await hass.async_block_till_done()
    attrs = hass.states.get(sensor_id).attributes
    assert attrs["automation_state"] == "paused"
    await hass.services.async_call(
        "climatiq",
        "resume",
        {"entity_id": sensor_id, "pause_until": attrs["pause_until"]},
        blocking=True,
    )
    assert hass.states.get(sensor_id).attributes["automation_state"] == "active"
    assert len(writes) == 1
    print("OK: opt-in, HTTP heating command, device readback, pause and resume")

    result = await flow.async_init(
        "climatiq",
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    key = result["flow_id"]
    result = await flow.async_configure(
        key, {"url": backend, "name": "Test", "learning_only": True}
    )
    assert result["step_id"] == "learning_options"
    result = await flow.async_configure(key, {"mpc_control": True})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    decision = hass.states.get(sensor_id).attributes["mpc_decision"]
    assert decision["status"] == "active", decision
    (forecast,) = [
        s
        for s in hass.states.async_all("sensor")
        if s.attributes.get("climatiq_metric") == "consumption_forecast"
    ]
    assert forecast.attributes["sources"][0] == "mpc"
    assert len(forecast.attributes["power_w"]) == 192 and len(writes) == 1
    print("OK: live MPC reconfiguration and quarter-hour load forecast")
    controls = {
        state.attributes["climatiq_metric"]: state.entity_id
        for state in hass.states.async_all()
        if state.attributes.get("climatiq_metric", "").startswith("trip_")
    }
    assert len(controls) == 4, controls
    metrics = {
        s.attributes.get("climatiq_metric"): s
        for s in hass.states.async_all()
        if s.attributes.get("scope") != "zone"
    }
    assert {"comfort_24h", "building_model_60m", "heated_area_m2"} <= metrics.keys()
    for category in ("setpoint", "fan", "cooling", "energy", "recovery"):
        error = metrics["forecast_" + category]
        assert error.state == "unknown" and error.attributes["samples"] == 0, error
    print("OK: five forecast diagnostics, no backfilled observations")
    reference = metrics["reference_status"]
    assert (
        reference.state == "no_data" and reference.attributes["tracking"] == "observing"
    ), reference
    assert reference.attributes["next_reference_w"] >= 0
    assert metrics["reference_savings_7d"].state == "unknown" and len(writes) == 1
    print("OK: virtual thermostat forecast without speculative savings or writes")
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": metrics["heated_area_m2"].entity_id, "value": 95},
        blocking=True,
    )
    assert entry.data["heated_area_m2"] == 95
    ventilation = hass.states.get(sensor_id).attributes["building_model"]["ventilation"]
    assert (
        ventilation["system_sensible_w"] == -167.5
        and ventilation["status"] == "learning"
    )
    print("OK: central ventilation, area and performance entities")
    assert hass.states.get(sensor_id).attributes["building_model"]["forecast_c"]["60"]
    for mode in ("away", "home"):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": controls["trip_mode"], "option": mode},
            blocking=True,
        )
        await entry.runtime_data.async_refresh()
        attrs = hass.states.get(sensor_id).attributes
        assert attrs["occupancy_plan"]["mode"] == mode and len(writes) == 1
    print(
        "OK: physical forecast and trip controls, cold-start fallback and cancellation"
    )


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
