"""The MPC runs behind a small host port, also without Home Assistant."""

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
import pytest

from custom_components.climatiq import (
    api,
    comfort,
    host as port,
    mpc_forecast,
    readings,
)
from custom_components.climatiq.ha_host import HomeAssistantHost, entry_store
from custom_components.climatiq.mpc import PredictiveControl
from pytest_homeassistant_custom_component.common import MockConfigEntry

ROOT = Path(__file__).resolve().parents[1]

HEADLESS = r"""
import asyncio, sys, types
from datetime import UTC, datetime, timedelta, timezone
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
        self.commands = []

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

    async def command(self, domain, service, data):
        self.commands.append((domain, service, data))

    async def supports_report_interval(self):
        return True

    async def fan_plan(self, payload):
        return "assist"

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


async def fan():
    # The real fan controller raises a cold room's fan through the host.
    from climatiq.fan_control import FanControl

    host = Host()
    unit = {"climate": "climate.a", "temperature": "sensor.a"}
    entry = SimpleNamespace(entry_id="x", data={
        "units": [unit], "url": "http://planner", "fan_control": True,
        "fan_start_hour": 0, "fan_end_hour": 24})
    sensor = SimpleNamespace(
        climate="climate.a", comfort_records=[], comfort_storage_valid=True)
    host.comfort_sensors = lambda: {"climate.a": sensor}
    host.report("climate.a", "heat", temperature=21, fan_mode="20%",
                fan_modes=["20%", "40%", "60%"], supported_features=9)

    async def saved():
        pass

    native = SimpleNamespace(
        host=host, devices=["climate.a"], units=[unit], entry=entry,
        data={"observed": {"climate.a": ["heat", 21, "20%"]}, "pending": None,
              "next_at": None},
        allowed={"climate.a"}, last_known=set(), holding=set(), running=True,
        _paused=lambda e: False, _fresh=lambda i: True, _save=saved,
        _compatible=lambda: True, snapshot=lambda: 1)
    control = FanControl(native)
    assert control._next("climate.a", "20%") == "40%"
    step = {"action": "assist", "before": "20%", "room_c": 20.5, "key": None}
    control.diagnostics["climate.a"] = {}
    await control._issue("climate.a", "40%", step, NOW, 1)
    assert host.commands == [
        ("climate", "set_fan_mode", {"entity_id": "climate.a", "fan_mode": "40%"})]
    assert native.data["pending"]["settings"][2] == "40%"
    # A rejected command must not stop the cycle. Readback decides later.
    from climatiq.host import CommandError

    async def reject(*call):
        raise CommandError

    accept, host.command = host.command, reject
    native.data.update(pending=None, next_at=None)
    await control._issue("climate.a", "40%", dict(step), NOW, 1)
    assert native.data["pending"]["settings"][2] == "40%"
    host.command = accept
    # Fan hours follow the wall clock: noon UTC is outside 0 to 12 h in UTC,
    # and inside it four hours further west.
    control.config = {**entry.data, "fan_end_hour": 12}
    assert control._window(NOW) is False
    host.local = lambda moment: moment.astimezone(timezone(timedelta(hours=-4)))
    assert control._window(NOW) is True
    # Recent "too warm" feedback blocks a trial.
    assert control._quiet("climate.a", NOW, trial=True) is False
    sensor.comfort_records.append(
        {"climate": "climate.a", "feedback": "too_warm", "at": NOW.isoformat()})
    assert control._quiet("climate.a", NOW, trial=True) is True
    # Without its comfort sensor a unit never gets a louder fan.
    host.comfort_sensors = lambda: {}
    assert control._quiet("climate.a", NOW) is True
    assert not any(m.partition(".")[0] == "homeassistant" for m in sys.modules)


asyncio.run(main())
asyncio.run(fan())
print("fan ok")
"""


def test_mpc_and_fan_controller_run_without_home_assistant(tmp_path):
    script = tmp_path / "headless.py"
    script.write_text(HEADLESS)
    done = subprocess.run(
        [sys.executable, "-I", script, ROOT / "custom_components/climatiq"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "headless ok" in done.stdout and "fan ok" in done.stdout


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


@pytest.mark.parametrize("error", [HomeAssistantError, ServiceValidationError])
async def test_rejected_commands_become_command_errors(hass, error):
    host = HomeAssistantHost(hass, MockConfigEntry(domain="climatiq", data={}))
    calls = []

    async def service(call):
        calls.append(dict(call.data))
        if len(calls) > 1:
            raise error("rejected")

    hass.services.async_register("climate", "set_fan_mode", service)
    data = {"entity_id": "climate.a", "fan_mode": "40%"}
    await host.command("climate", "set_fan_mode", data)
    assert calls == [data]
    with pytest.raises(port.CommandError):
        await host.command("climate", "set_fan_mode", data)


def test_shared_names_keep_their_meaning():
    assert api.BackendError is port.BackendError
    for value in (
        "2026-12-27T12:00:00+00:00",
        "2026-12-27T12:00:00.123456+01:00",
        "2026-12-27T12:00:00Z",
        "2026-12-27T12:00:00",
        "2026-12-27",
        "",
        "yesterday",
        None,
        5,
    ):
        assert readings.timestamp(value) == comfort.timestamp(value), value
    # Home Assistant raises here. A damaged record must not stop the controller.
    assert readings.timestamp("2026-13-27T12:00:00+00:00") is None
