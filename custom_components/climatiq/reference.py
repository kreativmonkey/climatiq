"""Passive HA adapter for the virtual thermostat. Never submit model inputs or commands."""

from datetime import timedelta
import logging
from math import isfinite

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from . import DOMAIN
from .core.reference import ReferenceRun, WEEK
from .economic_slots import slots, _integral, _intervals, _time
from .mpc import _level, _verified, sources

_LOGGER = logging.getLogger(__name__)


def reference_store(hass, entry_id):
    return Store(
        hass, 1, f"{DOMAIN}.{entry_id}.reference", private=True, atomic_writes=True
    )


def tariff(plan, config, now):
    """Same price and forecast PV headroom for both paths, including export value."""
    # Measured export is downstream of actual heating. Reusing that reading for
    # a different load would count part of the actual consumption twice.
    context = {**config, "surplus_entity": None}
    window = slots(plan, context, now, horizon=1)
    if not window or not -100 <= window[0]["price"] <= 100:
        return None
    price = window[0]["price"]
    if not any(
        config.get(k) for k in ("pv_entity", "pv_tomorrow_entity", "surplus_entity")
    ):
        return price, 0, 0
    export = config.get("export_eur_kwh")
    if not (
        type(export) in (float, int)
        and 0 <= export <= 100
        and config.get("base_load_kw") is not None
    ):
        return None
    # The control planner can conservatively substitute zero for unavailable
    # production. Billing comparisons instead require a full forecast.
    rows = _intervals(plan.get("pv_production"), "at", "production_kw", minutes=30)
    width = timedelta(minutes=15)
    generated = _time(plan.get("generated_at"))
    if (
        generated is None
        or not timedelta(0) <= now - generated <= timedelta(days=1)
        or not 0 <= config["base_load_kw"] <= 100
        or _integral([r for r in rows if r[2] >= 0], now, now + width)[1] != width
        or not any(
            config.get(key) and plan.get("sources", {}).get(key) == "available"
            for key in ("pv_entity", "pv_tomorrow_entity")
        )
    ):
        return None
    return price, window[0]["solar_kw"], export


def energy_reading(state):
    if (
        not _verified(state)
        or state.attributes.get("device_class") != "energy"
        or state.attributes.get("state_class") not in ("total", "total_increasing")
    ):
        return None
    try:
        unit = state.attributes.get("unit_of_measurement")
        if unit not in ("Wh", "kWh", "MWh"):
            return None
        value = EnergyConverter.convert(float(state.state), unit, "kWh")
        if isfinite(value) and value >= 0:
            return state.last_reported.timestamp(), value
    except (ValueError, TypeError, OverflowError):
        pass
    return None


class Reference:
    def __init__(self, hass, entry):
        self.hass = hass
        self.config = entry.data
        self.store = reference_store(hass, entry.entry_id)
        self.run = ReferenceRun()
        self.data = {}
        self.saved_end = None
        self.mapping = {
            **sources(self.config),
            "energy": self.config["energy_sensor"],
            "automatic_heat": sorted(self.config.get("automatic_heat") or []),
            "air": [
                [
                    cfg.get(prefix + k)
                    for k in (
                        "supply_temperature",
                        "extract_temperature",
                        "ventilation_flow",
                    )
                ]
                for cfg, prefix in [
                    (self.config, ""),
                    *((u, "local_") for u in self.config["units"]),
                ]
            ],
        }

    async def load(self):
        try:
            saved = await self.store.async_load()
            if saved and saved.get("mapping") == self.mapping:
                now = dt_util.utcnow().timestamp()
                rows = saved["rows"]
                if (
                    not isinstance(rows, list)
                    or len(rows) > 672
                    or not all(
                        isinstance(r, dict)
                        and type(r.get("end")) in (float, int)
                        and type(r.get("start")) in (float, int)
                        and 0 <= r["start"] + 900 == r["end"] <= now
                        and (not i or rows[i - 1]["end"] <= r["start"])
                        for i, r in enumerate(rows)
                    )
                ):
                    raise ValueError("Invalid reference intervals")
                self.run = ReferenceRun([r for r in rows if r["start"] >= now - WEEK])
                self.saved_end = self.run.rows[-1]["end"] if self.run.rows else None
        except Exception:
            _LOGGER.warning("Unable to restore reference comparison", exc_info=True)

    def _frame(self, mpc, profiles, rooms):
        frame = mpc.reference_frame
        if not frame or mpc.diagnostics.get("status") == "stale":
            return None
        data = mpc.native.data
        units = []
        for unit, profile, room in zip(frame["units"], profiles, rooms, strict=True):
            entity = unit["entity"]
            device = self.hass.states.get(entity)
            until = data["paused"].get(entity)
            if (
                not _verified(device)
                or room.get("automation_state") not in ("active", "holding", "blocked")
                or data.get("held", {}).get(entity)
                or (until and dt_util.parse_datetime(until) > dt_util.utcnow())
                or room.get("room_sensor_quality", {}).get("status")
                in ("missing", "suspect", "stale")
            ):
                return None
            modes = device.attributes.get("hvac_modes") or ()
            units.append(
                {
                    **unit,
                    "step_c": profile["step_c"],
                    "device_min_c": profile["device_min_c"],
                    "device_max_c": profile["device_max_c"],
                    "can_start": entity in self.mapping["automatic_heat"]
                    and "off" in modes
                    and "heat" in modes,
                    "fan_levels": [
                        _level(label)
                        for label in device.attributes.get("fan_modes") or ()
                        if _level(label)
                    ],
                }
            )
        # A normal write blocks all heads during readback. Finish measurements
        # but wait for confirmed settings before starting the next prediction.
        return {
            **frame,
            "units": units,
            "power_fresh": frame["power_fresh"] and not data["pending"],
        }

    async def update(self, mpc, profiles, rooms):
        """Observe only after the actual controller has finished its cycle."""
        try:
            now = dt_util.utcnow()
            meter = energy_reading(self.hass.states.get(self.config["energy_sensor"]))
            frame = self._frame(mpc, profiles, rooms)
            issue = None
            if frame and meter:
                # The reading may have arrived while awaiting command confirmation.
                frame["ts"] = now.timestamp()
                price = tariff(mpc.inputs[2], self.config, now)
                self.run.observe(mpc.model, frame, meter, price)
            else:
                self.run.interrupt(now.timestamp(), meter)
                issue = "unavailable"
            self.data = self.run.summary(now.timestamp(), issue)
            if self.run.rows and self.run.rows[-1]["end"] != self.saved_end:
                await self.store.async_save(
                    {"mapping": self.mapping, "rows": list(self.run.rows)}
                )
                self.saved_end = self.run.rows[-1]["end"]
        except Exception:
            self.run.reset()
            self.data = {"status": "no_data", "tracking": "error"}
            _LOGGER.exception("Virtual thermostat comparison unavailable")
