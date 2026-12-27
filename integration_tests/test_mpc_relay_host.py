"""The complete command relay, driven without Home Assistant."""

import subprocess
import sys

import pytest
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.const import UnitOfTemperature
from homeassistant.core import valid_entity_id
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq import readings
from custom_components.climatiq.ha_host import HomeAssistantHost
from integration_tests.test_mpc_host import HEADLESS, ROOT

RELAY = (
    HEADLESS.split("async def main")[0]
    + r"""
from climatiq.native import NativeControl


class Rejected(Exception):
    pass


class RelayHost(Host):
    celsius = True

    def __init__(self):
        super().__init__()
        self.watching, self.tasks, self.plans = None, [], []

    def states_of(self, domain):
        return [s for e, s in self.states_by_id.items() if e.startswith(domain + ".")]

    async def control(self, payload, *, mode, readback=None):
        self.plans.append(payload)
        room = payload["units"][0]
        if room["blocked"] or room["samples"][-1][1] >= room["min_c"]:
            return None
        return {"index": 0, "from_c": room["setpoint_c"],
                "to_c": room["setpoint_c"] + room["step_c"]}

    def watch(self, entities, changed):
        self.watching = changed

    def task(self, work, name):
        self.tasks.append(work)

    async def settle(self):
        while self.tasks:
            await self.tasks.pop(0)

    def trip_settings(self):
        return {"mode": "home"}

    def refresh(self, entity=None):
        pass

    def selection_issues(self, data):
        pass

    def fault(self, message):
        return RuntimeError(message)

    def rejection(self, message):
        return Rejected(message)


async def relay():
    host = RelayHost()
    # The port offers states(domain); the base test host keeps a plain dict.
    host.states_by_id = host.states
    host.states = host.states_of
    host.state = host.states_by_id.get

    async def device(target, mode="heat"):
        old = host.state("climate.a")
        host.states_by_id["climate.a"] = SimpleNamespace(
            entity_id="climate.a", state=mode, last_reported=host.clock,
            last_updated=host.clock, last_changed=host.clock,
            attributes={"temperature": target, "fan_mode": "20%", "min_temp": 16,
                        "max_temp": 30, "target_temp_step": 0.5,
                        "supported_features": 9, "hvac_modes": ["off", "heat"]})
        if host.watching:
            host.watching("climate.a", old, host.state("climate.a"))
            await host.settle()

    def room(value):
        host.states_by_id["sensor.a"] = SimpleNamespace(
            entity_id="sensor.a", state=str(value), last_reported=host.clock,
            last_updated=host.clock, last_changed=host.clock,
            attributes={"unit_of_measurement": "\N{DEGREE SIGN}C"})

    async def cycle(control, target, value):
        room(value)
        profile = {
            "mode": "heat", "setpoint_c": target, "min_c": 21, "max_c": 23,
            "samples": [[600, value + 0.1], [300, value + 0.05], [0, value]],
            "step_c": 0.5, "device_min_c": 16, "device_max_c": 30}
        await control.cycle([profile], 3, control.snapshot())

    unit = {"climate": "climate.a", "temperature": "sensor.a", "min_c": 21,
            "max_c": 23}
    entry = SimpleNamespace(entry_id="x", data={
        "units": [unit], "url": "http://planner", "native_control": True})
    room(20)
    await device(21)
    control = NativeControl(host, entry)
    await control.load()
    control.start()

    # A cold room raises the setpoint once and waits for the readback.
    await cycle(control, 21, 20)
    assert host.commands == [
        ("climate", "set_temperature", {"entity_id": "climate.a", "temperature": 21.5})
    ], (host.commands, control.status("climate.a"), host.plans)
    assert control.data["pending"]["settings"][1] == 21.5
    host.clock += timedelta(seconds=5)
    await device(21.5)
    assert control.data["pending"] is None
    assert control.data["readback"]["climate.a"]["result"] == "confirmed"

    # A person changes the unit: control pauses and sends nothing.
    host.clock += timedelta(minutes=16)
    await device(24)
    status, until = control.status("climate.a")
    assert status == "paused"
    await cycle(control, 24, 20)
    assert len(host.commands) == 1

    # The pause survives a restart. Only its current token releases it.
    again = NativeControl(host, entry)
    await again.load()
    again.start()
    await cycle(again, 24, 20)
    assert again.status("climate.a") == ("paused", until)
    try:
        await again.resume("climate.a", "2020-01-01T00:00:00+00:00")
    except Rejected:
        pass
    else:
        raise AssertionError("stale pause accepted")
    await again.resume("climate.a", until)
    assert again.status("climate.a")[0] != "paused"
    host.clock += timedelta(minutes=16)
    room(20)
    await device(24)
    await cycle(again, 24, 19.9)
    assert len(host.commands) == 2, again.status("climate.a")

    # Without Celsius the relay stays silent.
    wanted = again.data["pending"]["settings"][1]
    host.clock += timedelta(seconds=5)
    await device(wanted)
    assert again.data["pending"] is None
    host.clock += timedelta(minutes=16)
    await device(wanted)
    host.celsius = False
    await cycle(again, wanted, 19.8)
    assert len(host.commands) == 2
    assert again.status("climate.a")[0] == "disconnected"
    host.celsius = True

    # A rejected command must not fail the cycle. The readback decides.
    from climatiq.host import CommandError

    rejected = []

    async def reject(*call):
        rejected.append(call)
        raise CommandError

    accept, host.command = host.command, reject
    host.clock += timedelta(seconds=30)
    await cycle(again, wanted, 19.7)
    assert len(rejected) == 1, again.status("climate.a")
    assert again.data["pending"]["settings"][1] == wanted + 0.5
    host.command = accept

    # Damaged state never becomes a new controller.
    host.stores["control"].data = {"paused": 1}
    try:
        await NativeControl(host, entry).load()
    except RuntimeError:
        pass
    else:
        raise AssertionError("damaged state accepted")
    assert not any(m.partition(".")[0] == "homeassistant" for m in sys.modules)
    print("relay ok")


asyncio.run(relay())
"""
)


def test_relay_controls_pauses_and_restores_without_home_assistant(tmp_path):
    script = tmp_path / "relay.py"
    script.write_text(RELAY)
    done = subprocess.run(
        [sys.executable, "-I", script, ROOT / "custom_components/climatiq"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "relay ok" in done.stdout


def test_climate_ids_and_feature_match_home_assistant():
    assert readings.TARGET_TEMPERATURE_FEATURE == (
        ClimateEntityFeature.TARGET_TEMPERATURE
    )
    for value in (
        "climate.a",
        "climate.a_b1",
        "climate._a",
        "climate.a_",
        "climate.a__b",
        "climate.A",
        "climate.",
        "climate.a.b",
        "climate.a b",
        "climate.a\n",
        "climate.\u00e4",
        "sensor.a",
        "xclimate.a",
        "climate",
        "",
    ):
        expected = valid_entity_id(value) and value.startswith("climate.")
        assert readings.climate_id(value) == expected, value
    assert not readings.climate_id(None) and not readings.climate_id(5)


async def test_home_assistant_host_keeps_error_types_and_units(hass):
    host = HomeAssistantHost(hass, None)
    # Setup and services rely on these exact types.
    assert type(host.fault("x")) is HomeAssistantError
    assert type(host.rejection("x")) is ServiceValidationError
    assert hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS
    assert host.celsius is True
    hass.config.units = US_CUSTOMARY_SYSTEM
    assert host.celsius is False


@pytest.mark.parametrize("entity", [None, "climate.a"])
def test_refresh_republishes_one_or_all_units(hass, entity):
    from types import SimpleNamespace

    from custom_components.climatiq import DOMAIN

    entry, written = object(), []

    def sensor(climate, owner):
        return SimpleNamespace(
            climate=climate,
            coordinator=SimpleNamespace(config_entry=owner),
            async_write_ha_state=lambda: written.append(climate),
        )

    hass.data[DOMAIN] = [
        sensor("climate.a", entry),
        sensor("climate.b", entry),
        sensor("climate.other", object()),
    ]
    HomeAssistantHost(hass, entry).refresh(entity)
    assert written == ([entity] if entity else ["climate.a", "climate.b"])


async def test_watch_reports_removal_and_ends_with_the_entry(hass):
    entry = MockConfigEntry(domain="climatiq", data={})
    entry.add_to_hass(hass)
    seen = []
    HomeAssistantHost(hass, entry).watch(
        ["climate.a"], lambda entity, old, new: seen.append((entity, old, new))
    )
    hass.states.async_set("climate.a", "heat")
    hass.states.async_set("climate.b", "heat")
    await hass.async_block_till_done()
    assert [(e, old, new.state) for e, old, new in seen] == [
        ("climate.a", None, "heat")
    ]
    hass.states.async_remove("climate.a")
    await hass.async_block_till_done()
    assert len(seen) == 2 and seen[1][1].state == "heat" and seen[1][2] is None
    await entry._async_process_on_unload(hass)
    hass.states.async_set("climate.a", "off")
    await hass.async_block_till_done()
    assert len(seen) == 2


async def test_removing_the_entry_removes_the_control_store(hass, hass_storage):
    from custom_components.climatiq import async_remove_entry
    from custom_components.climatiq.ha_host import controller_store

    entry = MockConfigEntry(domain="climatiq", entry_id="abc")
    await controller_store(hass, "abc").async_save({"paused": {}})
    assert "climatiq.abc.control" in hass_storage
    await async_remove_entry(hass, entry)
    assert "climatiq.abc.control" not in hass_storage


@pytest.mark.parametrize("defrost, ready", [("on", False), ("off", True), (None, True)])
def test_active_defrost_blocks_device_selection(hass, defrost, ready):
    from types import SimpleNamespace

    from custom_components.climatiq.selection import DeviceSelection

    hass.states.async_set("climate.a", "heat")
    if defrost:
        hass.states.async_set("binary_sensor.defrost", defrost)
    data = {
        "automatic_selection": ["climate.a"],
        "defrost_active": "binary_sensor.defrost",
    }
    selection = object.__new__(DeviceSelection)
    selection.inhibited = False
    selection.control = SimpleNamespace(
        host=HomeAssistantHost(hass, None),
        entry=SimpleNamespace(data=data),
        devices=["climate.a"],
        data={"observed": {"climate.a": ["heat", 21, None]}},
    )
    assert selection._ready([{"mode": "heat"}]) is ready
