"""The MPC runs behind a small host port, also without Home Assistant."""

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.util import dt as dt_util

from custom_components.climatiq import mpc_forecast, readings
from custom_components.climatiq.ha_host import HomeAssistantHost, entry_store
from custom_components.climatiq.mpc import PredictiveControl
from pytest_homeassistant_custom_component.common import MockConfigEntry

ROOT = Path(__file__).resolve().parents[1]

HEADLESS = r"""
import asyncio, sys, types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace


class NoHomeAssistant:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == "homeassistant":
            raise ModuleNotFoundError("blocked: " + name)


sys.meta_path.insert(0, NoHomeAssistant())
# The package initializer is the Home Assistant entry point, so skip it.
package = types.ModuleType("climatiq")
package.__path__ = [sys.argv[1]]
sys.modules["climatiq"] = package

from climatiq.mpc import PredictiveControl

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


class Storage:
    def __init__(self, key):
        self.key, self.data = key, None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


class Host:
    def __init__(self):
        self.clock, self.states, self.stores = NOW, {}, {}

    def now(self):
        return self.clock

    def local(self, moment):
        return moment.astimezone(UTC)

    zone = UTC

    def state(self, entity):
        return self.states.get(entity)

    def storage(self, name):
        return self.stores.setdefault(name, Storage(name))

    def seed_path(self, suffix):
        return Path("/nonexistent") / suffix

    async def run(self, function, *args):
        return function(*args)

    async def power_quarters(self, entity, now):
        return {}

    def comfort_sensors(self):
        return {}

    def report(self, entity, value, **attributes):
        self.states[entity] = SimpleNamespace(
            entity_id=entity, state=str(value), attributes=attributes,
            last_reported=self.clock, last_updated=self.clock)


async def main():
    host = Host()
    unit = {"climate": "climate.a", "temperature": "sensor.a"}
    native = SimpleNamespace(
        host=host, devices=["climate.a"], units=[unit],
        entry=SimpleNamespace(entry_id="x", data={
            "units": [unit], "power_sensor": "sensor.p",
            "outdoor_temperature": "sensor.o"}),
        fan=SimpleNamespace(config={}),
        data={"observed": {"climate.a": ["heat", 21, "20%"]}, "pending": None},
        _fresh=lambda i: True, _unused_report=lambda i: True)
    control = PredictiveControl(native, host)
    await control.load()
    assert control.loaded
    for step in range(9):
        host.clock = NOW + timedelta(seconds=300 * step)
        host.report("climate.a", "heat", temperature=21, fan_mode="20%")
        host.report("sensor.a", 20.5)
        host.report("sensor.p", 500)
        host.report("sensor.o", 3)
        control.prepare(host.clock, 500, 3, {}, False, True)
        profile = {
            "mode": "heat", "setpoint_c": 21, "min_c": 21, "max_c": 23,
            "samples": [[600, 20.5], [300, 20.5], [0, 20.5]], "step_c": 0.5,
            "device_min_c": 16, "device_max_c": 30, "blocked": False,
        }
        await control.decide([profile], None, False)
        assert control.diagnostics["status"] == "active", control.diagnostics
    assert control.model["samples"] >= 1
    assert control.forecast["power_w"][0] is not None
    await control.save()
    again = PredictiveControl(native, host)
    await again.load()
    assert again.model["samples"] == control.model["samples"]
    assert not any(m.partition(".")[0] == "homeassistant" for m in sys.modules)
    print("headless ok")


asyncio.run(main())
"""


def test_mpc_plans_learns_and_restores_without_home_assistant(tmp_path):
    script = tmp_path / "headless.py"
    script.write_text(HEADLESS)
    done = subprocess.run(
        [sys.executable, "-I", script, ROOT / "custom_components/climatiq"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "headless ok" in done.stdout


def test_fan_feature_matches_home_assistant():
    assert readings.FAN_MODE_FEATURE == ClimateEntityFeature.FAN_MODE


async def test_home_assistant_host_keeps_existing_storage_and_clock(hass, freezer):
    entry = MockConfigEntry(domain="climatiq", entry_id="abc")
    host = HomeAssistantHost(hass, entry)
    # Keys and seed paths of existing installations must never change.
    assert host.storage("mpc").key == "climatiq.abc.mpc"
    assert host.storage("mpc.invalid").key == "climatiq.abc.mpc.invalid"
    assert entry_store(hass, "abc", "mpc").key == host.storage("mpc").key
    with patch("custom_components.climatiq.ha_host.Store") as store:
        host.storage("mpc")
    store.assert_called_once_with(
        hass, 1, "climatiq.abc.mpc", private=True, atomic_writes=True
    )
    assert str(host.seed_path(".mpc.json")) == hass.config.path(
        "climatiq_import", "abc.mpc.json"
    )
    assert host.now() == dt_util.utcnow()
    await hass.config.async_set_time_zone("Europe/Berlin")
    assert host.zone == ZoneInfo("Europe/Berlin")
    assert host.local(datetime(2026, 1, 1, 12, tzinfo=UTC)).hour == 13
    hass.states.async_set("sensor.x", "1")
    assert host.state("sensor.x").state == "1" and host.state("sensor.y") is None


def test_forecast_profile_follows_the_given_zone():
    """Quarters group by the zone's local days, not by UTC days."""
    quarter = int(datetime(2026, 12, 25, 23, 30, tzinfo=UTC).timestamp())
    state = {"quarters": {str(quarter - 86400 * k): [90000, 900] for k in range(3)}}
    berlin = mpc_forecast._profile(state, quarter + 900, ZoneInfo("Europe/Berlin"))
    assert {q for _, q in berlin} == {2}
    assert {q for _, q in mpc_forecast._profile(state, quarter + 900, UTC)} == {94}


async def test_published_forecast_uses_the_installation_zone(hass):
    await hass.config.async_set_time_zone("Europe/Berlin")
    entry = SimpleNamespace(entry_id="abc", data={"units": []})
    native = SimpleNamespace(entry=entry, devices=[], units=[])
    control = PredictiveControl(native, HomeAssistantHost(hass, entry))
    control.meter = {"ts": 1800000000, "power_w": 400, "power_fresh": True}
    with patch(
        "custom_components.climatiq.mpc_forecast.forecast", return_value={}
    ) as forecast:
        await control.publish()
    assert forecast.call_args.args[4] == ZoneInfo("Europe/Berlin")


async def test_removing_the_entry_removes_the_mpc_store(hass, hass_storage):
    from custom_components.climatiq import async_remove_entry

    entry = MockConfigEntry(domain="climatiq", entry_id="abc")
    await entry_store(hass, "abc", "mpc").async_save({"model": {}})
    assert "climatiq.abc.mpc" in hass_storage
    await async_remove_entry(hass, entry)
    assert "climatiq.abc.mpc" not in hass_storage
