"""Home Assistant adapter for the portable building and return planner."""

import asyncio
from copy import deepcopy
import logging
from pathlib import Path

from homeassistant.helpers.storage import Store

from . import DOMAIN, trip
from .core import recovery_score
from .core.controller import evaluate
from .economic_slots import slots
from .fan_levels import _percent
from .readings import _read_seed
from .ha_host import HomeAssistantHost
from .native import _permit_starts, _eligible

_LOGGER = logging.getLogger(__name__)


def building_store(hass, entry_id):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.building", private=True, atomic_writes=True
    )


def _calculate(state, frame, settings, energy, config, now):
    window = []
    if settings["mode"] != "home":
        window = slots(energy, config, now, horizon=192, allow_unpriced=True)
        if config.get("economic_control") is not True:
            window = [{"outdoor_c": slot["outdoor_c"]} for slot in window]
    return evaluate(state, frame, settings, window, config.get("export_eur_kwh"))


def _measured(state):
    return state is not None and not any(
        state.attributes.get(attr) for attr in ("restored", "assumed_state")
    )


class Habitat:
    """Learn by thermometer identity. Never persist an operating mode in the model."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.store = building_store(hass, entry.entry_id)
        self.lock = asyncio.Lock()
        self.state = {}
        self.recovery = {}
        self.recovery_metrics = recovery_score.summary({})
        self.last_saved = 0
        self.loaded = False

    async def load(self):
        try:
            saved = await self.store.async_load()
            if saved is None:
                path = Path(
                    self.hass.config.path(
                        "climatiq_import", self.entry.entry_id + ".building.json"
                    )
                )
                saved = await self.hass.async_add_executor_job(_read_seed, path)
                if saved and saved.get("sources") != self.sources():
                    raise ValueError("Building seed does not match this installation")
            if saved:
                if saved["schema"] != 1 or not isinstance(saved["state"], dict):
                    raise ValueError("Invalid building checkpoint")
                self.state = saved["state"]
                # A restart is a gap: discard pending integrations and forecasts.
                self.state.pop("previous", None)
                for zone in self.state.get("homes", {}).values():
                    zone.pop("window", None)
                    zone["pending"] = {}
                if saved.get("sources") == self.sources():
                    try:
                        self.recovery = saved.get("recovery_score", {})
                        recovery_score.interrupt(self.recovery)
                        self.recovery_metrics = recovery_score.summary(self.recovery)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        self.recovery = {}
                        _LOGGER.warning("Ignoring invalid recovery metrics")
            self.loaded = True
        except Exception:
            _LOGGER.exception("Building history unavailable, retaining home comfort")

    def sources(self):
        config = self.entry.data
        return {
            "rooms": {u["climate"]: u["temperature"] for u in config["units"]},
            "outdoor": config.get("outdoor_temperature"),
            "power": config.get("power_sensor"),
        }

    async def save(self):
        async with self.lock:
            await self._checkpoint()

    async def _checkpoint(self):
        if not self.loaded or not self.state:
            return
        try:
            await self.store.async_save(
                {
                    "schema": 1,
                    "sources": self.sources(),
                    "state": deepcopy(self.state),
                    "recovery_score": deepcopy(self.recovery),
                }
            )
            self.last_saved = self.state.get("ts", 0)
        except Exception:
            _LOGGER.exception("Could not save thermal zones")

    async def update(
        self, now, rooms, profiles, suspect, outside, watts, energy, native, air=None
    ):
        """Apply validated temporary bands to this poll only. Never edit entry.data."""
        if not self.loaded:
            return [{"building_status": "storage_error"} for _ in rooms]
        config = self.entry.data
        settings = trip.settings(self.hass, self.entry.entry_id)
        units = []
        defrost = config.get("defrost_active")
        inhibited = bool(defrost and self.hass.states.is_state(defrost, "on"))
        candidates = [p.copy() for p in profiles]
        _permit_starts(HomeAssistantHost(self.hass, self.entry), config, candidates)
        for unit, room, profile in zip(config["units"], rooms, candidates, strict=True):
            entity = unit["climate"]
            sensor = unit["temperature"] or entity
            probe = self.hass.states.get(sensor)
            device = self.hass.states.get(entity)
            valid = _measured(probe) and entity not in suspect
            measured = _measured(device) and not inhibited
            units.append(
                {
                    **room,
                    "entity": entity,
                    "temperature": sensor,
                    "kind": "air_to_air",
                    "available": bool(
                        measured
                        and valid
                        and _eligible(profile, device)
                        and not native._paused(entity)
                        and entity not in native.restoring
                    ),
                    "step_c": profile["step_c"],
                    "device_min_c": profile["device_min_c"],
                    "device_max_c": profile["device_max_c"],
                    "room_c": room["room_c"] if valid else None,
                    "reported_ts": probe.last_reported.timestamp() if valid else None,
                    "setpoint_c": profile["setpoint_c"] if measured else None,
                    "mode": profile["mode"] if measured else "unknown",
                    "fan": float(_percent(device.attributes.get("fan_mode")) or 0)
                    if measured
                    else 0,
                }
            )
        frame = {
            "ts": now.timestamp(),
            "units": units,
            "outdoor_c": outside,
            "power_w": watts,
            **(air or {}),
        }
        async with self.lock:
            result = await self.hass.async_add_executor_job(
                _calculate, self.state, frame, settings, energy, config, now
            )
            try:
                if (
                    not native.running
                    or not native._compatible()
                    or inhibited
                    or any(native._paused(u["entity"]) for u in units)
                ):
                    recovery_score.interrupt(self.recovery)
                else:
                    # Only obtain a weather window on the transition out of setback.
                    window = []
                    if any("setback" in z for z in self.recovery.values()) and any(
                        info["occupancy_plan"]["reason"] in ("home", "recover_now")
                        for info in result
                    ):
                        window = slots(
                            energy, config, now, horizon=32, allow_unpriced=True
                        )
                    recovery_score.observe(self.recovery, frame, result, window)
                self.recovery_metrics = recovery_score.summary(self.recovery)
            except Exception:
                self.recovery = {}
                self.recovery_metrics = recovery_score.summary({})
                _LOGGER.exception("Discarding invalid recovery diagnostics")
            if frame["ts"] - self.last_saved >= 900:
                await self._checkpoint()
        for room, profile, info in zip(rooms, profiles, result, strict=True):
            request = info["occupancy_plan"]
            for key in ("min_c", "max_c"):
                room[key] = profile[key] = request[key]
            info.pop("entity")
            info["building_status"] = (
                "learning" if info["building_model"] else "no_data"
            )
        return result
