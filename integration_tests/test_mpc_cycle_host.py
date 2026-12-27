"""A complete installation polls, learns and controls without Home Assistant."""

import subprocess
import sys

import pytest
from homeassistant.core import CoreState
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.unit_conversion import (
    PowerConverter,
    TemperatureConverter,
    VolumeFlowRateConverter,
)
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq import units
from custom_components.climatiq.ha_host import HomeAssistantHost
from integration_tests.test_mpc_host import ROOT
from integration_tests.test_mpc_relay_host import RELAY

SCRIPT = (
    RELAY.split("async def relay")[0]
    + r"""
from climatiq.cycle import PollingCycle
from climatiq.host import BackendError, PollError


class PlantHost(RelayHost):
    temperature_unit = "\N{DEGREE SIGN}C"
    starting = False
    offline = False

    def __init__(self):
        super().__init__()
        self.silent = []
        self.states_by_id = self.states
        self.states = self.states_of
        self.state = self.states_by_id.get
        # Sensor feedback without any complaint.
        self.sensor = SimpleNamespace(
            climate="climate.a", unit={"min_c": 21, "max_c": 23}, comfort_records=[], comfort_storage_valid=True,
            comfort_preference=lambda: {})

    def comfort_sensors(self):
        return {"climate.a": self.sensor}

    async def control(self, payload, *, mode, readback=None):
        # Like the real planner, never decide on a single reading.
        if len(payload["units"][0]["samples"]) < 2:
            return None
        return await super().control(payload, mode=mode, readback=readback)

    async def assess(self, payload):
        if self.offline:
            raise BackendError
        return ["below" if u["room_c"] < u["min_c"] else "within"
                for u in payload["units"]], 0.1

    async def report_history(self, entities, *, hours):
        start = self.clock.timestamp()
        return {e: [(start - 300 * k, "20") for k in range(40, 0, -1)]
                for e in entities}

    def shared_device(self, first, second):
        return None

    def sensor_silent(self, issue_id, sensor, silent):
        self.silent.append((issue_id, sensor, silent))

    def put(self, entity, value, **attributes):
        old = self.state(entity)
        self.states_by_id[entity] = new = SimpleNamespace(
            entity_id=entity, state=str(value), attributes=attributes,
            last_reported=self.clock, last_updated=self.clock,
            last_changed=self.clock
            if old is None or old.state != str(value) else old.last_changed)
        return old, new


async def main():
    host = PlantHost()
    setpoint = 21.0

    async def device():
        old, new = host.put(
            "climate.a", "heat", temperature=setpoint, current_temperature=21,
            fan_mode="20%", fan_modes=["20%", "40%"], min_temp=16, max_temp=30,
            target_temp_step=0.5, supported_features=9, hvac_modes=["off", "heat"])
        if host.watching:
            host.watching("climate.a", old, new)
            await host.settle()

    unit = {"climate": "climate.a", "temperature": "sensor.a", "min_c": 21,
            "max_c": 23}
    entry = SimpleNamespace(entry_id="x", title="Plant", data={
        "units": [unit], "url": "http://planner", "native_control": True,
        "mpc_control": True, "power_sensor": "sensor.p",
        "outdoor_temperature": "sensor.o", "outdoor_humidity": None})
    celsius = {"unit_of_measurement": "\N{DEGREE SIGN}C"}
    await device()
    cycle = PollingCycle(host, entry)
    await cycle.habitat.load()
    await cycle.native.load()
    await cycle.native.mpc.load()
    await cycle.learning.load()
    await cycle.seed_cadence()
    cycle.native.start()

    statuses = set()
    for step in range(60):
        host.clock = NOW + timedelta(seconds=60 * step)
        host.put("sensor.p", 0.5 + step / 1000, unit_of_measurement="kW")
        host.put("sensor.o", 37.4, unit_of_measurement="\N{DEGREE SIGN}F")
        if step % 5 == 0:
            host.put("sensor.a", round(20.4 - step / 1000, 3), **celsius)
        cycle.data = await cycle.poll()
        room = cycle.data[0]
        statuses.add(room["mpc_decision"]["status"])
        # The device answers a command a few seconds later.
        if (cycle.native.data["pending"] or {}).get("settings"):
            setpoint = cycle.native.data["pending"]["settings"][1]
            host.clock += timedelta(seconds=5)
            await device()

    assert room["room_c"] == 20.345 and room["outdoor_c"] == 3, room
    assert room["comfort"] == "below"
    assert room["automation_state"] == "active", room["automation_state"]
    assert "active" in statuses, statuses
    # A cold room is heated step by step, and each step is confirmed.
    steps = [c[2]["temperature"] for c in host.commands]
    assert steps and steps == sorted(steps) and steps[0] == 21.5, host.commands
    assert cycle.native.data["readback"]["climate.a"]["result"] == "confirmed"
    assert cycle.native.mpc.model["samples"] >= 1
    assert abs(cycle.power[0] - 559) < 1e-6
    assert len(cycle.learning.rows["climate.a"]) > 5
    assert host.silent[-1] == ("room_sensor_x_1", "sensor.a", False)

    host.offline = True
    try:
        await cycle.poll()
    except PollError:
        pass
    else:
        raise AssertionError("poll without a backend succeeded")
    host.offline = False

    # Missing history is no reason to fail. Unloading clears the user notice.
    async def broken(*args, **kwargs):
        raise OSError("no history")

    history, host.report_history = host.report_history, broken
    await cycle.seed_cadence()
    host.report_history = history
    host.silent.clear()
    cycle.clear_sensor_issues()
    assert host.silent == [("room_sensor_x_1", "sensor.a", False)]

    # A preview is optional and never costs the poll.
    async def unavailable(payload):
        raise BackendError

    host.preview = unavailable
    monitor = PollingCycle(host, SimpleNamespace(entry_id="y", title="View", data={
        "units": [unit], "url": "http://planner", "enable_preview": True,
        "outdoor_temperature": "sensor.o", "outdoor_humidity": None}))
    assert (await monitor.poll())[0]["preview_reason"] == "unavailable"

    # Learned data survives a restart.
    await cycle.learning.save(force=True)
    await cycle.native.mpc.save()
    again = PollingCycle(host, entry)
    await again.native.load()
    await again.native.mpc.load()
    await again.learning.load()
    assert again.learning.sources == {"climate.a": "restored"}
    assert again.native.mpc.model["samples"] == cycle.native.mpc.model["samples"]
    again.clear_sensor_issues()
    assert not any(m.partition(".")[0] == "homeassistant" for m in sys.modules)
    print("cycle ok")


asyncio.run(main())
"""
)


def test_installation_runs_without_home_assistant(tmp_path):
    script = tmp_path / "cycle.py"
    script.write_text(SCRIPT)
    done = subprocess.run(
        [sys.executable, "-I", script, ROOT / "custom_components/climatiq"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "cycle ok" in done.stdout


@pytest.mark.parametrize(
    "table, converter, target",
    [(units.POWER, PowerConverter, "W"), (units.FLOW, VolumeFlowRateConverter, "m³/h")],
)
def test_unit_tables_match_home_assistant(table, converter, target):
    assert set(table) == {str(unit) for unit in converter.VALID_UNITS}
    for unit, ratio in table.items():
        for value in (0, 0.05, 1.25, 987.6):
            expected = converter.convert(value, unit, target)
            assert value / ratio == pytest.approx(expected, rel=1e-14)
            if table is units.POWER:
                assert value / ratio == expected


def test_temperatures_match_home_assistant():
    for unit in ("°C", "°F", "K"):
        for value in (-40, 0, 20.35, 68, 293.15):
            assert units.to_celsius(value, unit) == TemperatureConverter.convert(
                value, unit, "°C"
            )
    with pytest.raises(KeyError):
        units.to_celsius(20, "R")


def test_temperature_unit_and_start(hass):
    host = HomeAssistantHost(hass, None)
    assert host.temperature_unit == "°C" and host.starting is False
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert host.temperature_unit == "°F"
    hass.set_state(CoreState.starting)
    assert host.starting is True
    hass.set_state(CoreState.running)


def test_silent_sensor_issue_follows_the_sensor(hass):
    host, issues = HomeAssistantHost(hass, None), ir.async_get(hass)
    host.sensor_silent("room_1", "sensor.a", False)
    assert issues.async_get_issue("climatiq", "room_1") is None
    for _ in range(2):
        host.sensor_silent("room_1", "sensor.a", True)
        issue = issues.async_get_issue("climatiq", "room_1")
        assert issue.translation_key == "room_sensor_not_reporting"
        assert issue.translation_placeholders == {"sensor": "sensor.a"}
        assert issue.severity is ir.IssueSeverity.WARNING and not issue.is_fixable
    host.sensor_silent("room_1", "sensor.a", False)
    assert issues.async_get_issue("climatiq", "room_1") is None


def test_shared_device_needs_the_same_enabled_device(hass):
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)

    def sensor(name, device, **options):
        return entities.async_get_or_create(
            "sensor", "test", name, device_id=device and device.id, **options
        ).entity_id

    one, two = (
        devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("test", name)}
        )
        for name in ("one", "two")
    )
    first, second = sensor("t", one), sensor("h", one)
    host = HomeAssistantHost(hass, None)
    assert host.shared_device(first, second) == one.id
    for other in (
        first,
        None,
        "sensor.unknown",
        sensor("x", two),
        sensor("y", None),
        sensor("z", one, disabled_by=er.RegistryEntryDisabler.USER),
    ):
        assert host.shared_device(first, other) is None
    assert host.shared_device(None, second) is None


async def test_failed_poll_is_an_update_failure(hass):
    from unittest.mock import patch

    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.climatiq.coordinator import ClimatIQCoordinator
    from custom_components.climatiq.host import PollError

    coordinator = object.__new__(ClimatIQCoordinator)
    with patch.object(ClimatIQCoordinator, "poll", side_effect=PollError("offline")):
        with pytest.raises(UpdateFailed, match="offline"):
            await coordinator._async_update_data()
    # Unexpected errors keep their type and traceback.
    with patch.object(ClimatIQCoordinator, "poll", side_effect=ValueError):
        with pytest.raises(ValueError):
            await coordinator._async_update_data()


async def test_report_history_covers_the_requested_day(hass, freezer):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import patch

    from homeassistant.util import dt as dt_util

    now = dt_util.utcnow()
    row = SimpleNamespace(last_updated=now, state="20")
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={"sensor.a": [row]},
        ) as read,
    ):
        history = await HomeAssistantHost(hass, None).report_history(
            ["sensor.a"], hours=24
        )
    assert history == {"sensor.a": [(now.timestamp(), "20")]}
    assert read.call_args.args[1:] == (now - timedelta(hours=24), now, ["sensor.a"])
