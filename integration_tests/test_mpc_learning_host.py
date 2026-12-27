"""Learning, prices, building model and reference, without Home Assistant."""

import subprocess
import sys
from unittest.mock import patch

import pytest
from homeassistant.util.unit_conversion import EnergyConverter

from custom_components.climatiq import reference
from custom_components.climatiq.ha_host import HomeAssistantHost
from integration_tests.test_mpc_host import HEADLESS, ROOT
from pytest_homeassistant_custom_component.common import MockConfigEntry

SCRIPT = (
    HEADLESS.split("async def main")[0]
    + r"""
from climatiq.energy_plan import EnergyPlanner
from climatiq.habitat import Habitat
from climatiq.host import CommandError
from climatiq.learning import Learning
from climatiq.reference import Reference
from climatiq.thermal import ThermalModel


class FullHost(Host):
    def trip_settings(self):
        return {"mode": "home", "return_ts": None, "floor_c": 18.0,
                "max_recovery_minutes": 60}

    async def hourly_weather(self, entity):
        if entity == "weather.broken":
            raise CommandError
        return [{"datetime": (NOW + timedelta(hours=1)).isoformat(),
                 "temperature": 5}]


UNIT = {"climate": "climate.a", "temperature": "sensor.a", "humidity": None,
        "min_c": 21, "max_c": 23}
ENTRY = SimpleNamespace(entry_id="x", data={
    "units": [UNIT], "power_sensor": "sensor.p", "energy_sensor": "sensor.e",
    "outdoor_temperature": "sensor.o"})


async def learning(host):
    first = Learning(host, ENTRY, {"climate.a": ThermalModel()})
    await first.load()
    assert first.writable
    for step in range(3):
        at = (NOW + timedelta(seconds=300 * step)).timestamp()
        inputs = {"mode": "heat", "setpoint_c": 21, "room_reported_at": at}
        first.models["climate.a"].observe(at, 20 + step / 10, inputs)
        first.record("climate.a", at, 20 + step / 10, inputs)
    host.clock = NOW + timedelta(minutes=20)
    await first.save(force=True)
    assert not first.failed
    again = Learning(host, ENTRY, {"climate.a": ThermalModel()})
    await again.load()
    assert again.sources == {"climate.a": "restored"}
    assert list(again.rows["climate.a"]) == list(first.rows["climate.a"])
    # Another installation's data is kept aside and never used.
    host.stores["thermal"].data["entry_id"] = "other"
    other = Learning(host, ENTRY, {"climate.a": ThermalModel()})
    await other.load()
    assert other.sources == {"climate.a": "checkpoint_mismatch"}
    assert host.stores["thermal.rejected"].data["entry_id"] == "other"


async def prices(host):
    host.clock = NOW
    host.report("sensor.price", 0.3, unit_of_measurement="EUR/kWh",
                today=[{"total": 0.2}] * 96)
    host.report("weather.a", "sunny", temperature=4, temperature_unit="\N{DEGREE SIGN}C")
    config = {"price_entity": "sensor.price", "weather_entity": "weather.a"}
    plan = await EnergyPlanner(host).async_plan(config, NOW)
    assert plan["prices"][0]["eur_per_kwh"] == 0.2
    assert plan["hourly_weather"][0]["temperature_c"] == 5
    host.states["weather.broken"] = host.state("weather.a")
    plan = await EnergyPlanner(host).async_plan(
        {**config, "weather_entity": "weather.broken"}, NOW)
    assert "hourly_weather_unavailable" in plan["reasons"]


async def building(host):
    native = SimpleNamespace(running=True, restoring={}, _paused=lambda e: None,
                             _compatible=lambda: True)
    habitat = Habitat(host, ENTRY)
    await habitat.load()
    for step in range(3):
        host.clock = NOW + timedelta(seconds=300 * step)
        host.report("sensor.a", 21.5)
        host.report("climate.a", "heat", temperature=21, fan_mode="20%",
                    supported_features=9)
        room = {"min_c": 21, "max_c": 23, "room_c": 21.5}
        profile = {**room, "mode": "heat", "setpoint_c": 21, "step_c": 0.5,
                   "device_min_c": 16, "device_max_c": 30,
                   "samples": [[300, 21.5], [0, 21.5]]}
        result = await habitat.update(
            host.clock, [room], [profile], set(), 3, 500, None, native)
        assert result[0]["occupancy_plan"]["mode"] == "home", result
        assert room["min_c"] == 21 and room["max_c"] == 23
    # An active defrost is no valid observation of a head.
    frames = []
    from climatiq import habitat as module
    calculate = module._calculate

    def spy(state, frame, *rest):
        frames.append(frame)
        return calculate(state, frame, *rest)

    module._calculate = spy
    defrosting = SimpleNamespace(
        entry_id="x", data={**ENTRY.data, "defrost_active": "binary_sensor.d"})
    habitat.entry = defrosting
    for value, mode in (("off", "heat"), ("on", "unknown")):
        host.clock += timedelta(seconds=300)
        host.report("sensor.a", 21.5)
        host.report("climate.a", "heat", temperature=21, fan_mode="20%",
                    supported_features=9)
        host.report("binary_sensor.d", value)
        await habitat.update(
            host.clock, [dict(room)], [dict(profile)], set(), 3, 500, None, native)
        assert frames[-1]["units"][0]["mode"] == mode
    module._calculate = calculate
    habitat.entry = ENTRY
    await habitat.save()
    assert host.stores["building"].data["sources"] == habitat.sources()
    again = Habitat(host, ENTRY)
    await again.load()
    assert again.loaded and again.state["homes"].keys() == habitat.state["homes"].keys()


async def comparison(host):
    host.report("sensor.e", 5000, unit_of_measurement="Wh", device_class="energy",
                state_class="total_increasing")
    run = Reference(host, ENTRY)
    await run.load()
    mpc = SimpleNamespace(reference_frame=None, diagnostics={}, inputs=None, model={})
    await run.update(mpc, [], [])
    assert run.data.get("tracking") != "error", run.data
    # A running manual pause is excluded from the comparison, an old one is not.
    host.report("climate.a", "heat", hvac_modes=["off", "heat"])
    data = {"paused": {}, "pending": None}
    mpc.native = SimpleNamespace(data=data)
    mpc.reference_frame = {
        "units": [{"entity": "climate.a"}], "power_fresh": True, "ts": 0}
    profile = {"step_c": 0.5, "device_min_c": 16, "device_max_c": 30}
    room = {"automation_state": "active"}
    for minutes, used in ((None, True), (-1, True), (1, False)):
        if minutes is not None:
            data["paused"]["climate.a"] = (
                host.clock + timedelta(minutes=minutes)).isoformat()
        assert (run._frame(mpc, [profile], [room]) is not None) is used, minutes


async def main():
    host = FullHost()
    await learning(host)
    await prices(host)
    await building(host)
    await comparison(host)
    assert not any(m.partition(".")[0] == "homeassistant" for m in sys.modules)
    print("learning ok")


asyncio.run(main())
"""
)


def test_learning_and_planning_run_without_home_assistant(tmp_path):
    script = tmp_path / "learning.py"
    script.write_text(SCRIPT)
    done = subprocess.run(
        [sys.executable, "-I", script, ROOT / "custom_components/climatiq"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert "learning ok" in done.stdout


@pytest.mark.parametrize("unit", ["Wh", "kWh", "MWh"])
@pytest.mark.parametrize("value", [0, 0.1, 1234.567, 98765432.1])
def test_energy_units_match_home_assistant(unit, value):
    assert value / reference.PER_KWH[unit] == EnergyConverter.convert(
        value, unit, "kWh"
    )


async def test_removing_the_entry_removes_every_learned_store(hass, hass_storage):
    from custom_components.climatiq import async_remove_entry

    entry = MockConfigEntry(domain="climatiq", entry_id="abc")
    host = HomeAssistantHost(hass, entry)
    names = ("thermal", "building", "reference", "mpc", "control")
    for name in names:
        await host.storage(name).async_save({"x": 1})
        # Installations keep these exact keys.
        assert f"climatiq.abc.{name}" in hass_storage
    assert host.storage("thermal")._serialize_in_event_loop is False
    assert host.storage("thermal.rejected").key == "climatiq.abc.thermal.rejected"
    await async_remove_entry(hass, entry)
    assert not {f"climatiq.abc.{name}" for name in names} & set(hass_storage)


async def test_modules_keep_their_store_names_and_seed_files(hass):
    from custom_components.climatiq.habitat import Habitat
    from custom_components.climatiq.learning import Learning

    unit = {"climate": "climate.a", "temperature": "sensor.a"}
    data = {"units": [unit], "energy_sensor": "sensor.e"}
    entry = MockConfigEntry(domain="climatiq", entry_id="abc", data=data)
    host = HomeAssistantHost(hass, entry)
    learning, habitat = Learning(host, entry, {}), Habitat(host, entry)
    assert learning.storage.key == "climatiq.abc.thermal"
    assert habitat.store.key == "climatiq.abc.building"
    assert reference.Reference(host, entry).store.key == "climatiq.abc.reference"
    folder = hass.config.path("climatiq_import")
    assert str(learning.seed) == f"{folder}/abc.json"
    with patch("custom_components.climatiq.habitat._read_seed") as read:
        read.return_value = None
        await habitat.load()
    assert str(read.call_args.args[0]) == f"{folder}/abc.building.json"
