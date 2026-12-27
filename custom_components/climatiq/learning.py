"""Per-installation thermal checkpoints. No controller state is imported."""

import asyncio
from collections import deque
import json
import logging
import math
from pathlib import Path

from homeassistant.util import dt as dt_util

from . import cadence
from .core.short_cycle import CycleObserver
from .thermal import MAX_TRAIN
from .thermal_store import dump_model, fingerprint, restore_model, store

_LOGGER = logging.getLogger(__name__)
WEEK = 7 * 86400


def _finite(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def _report_limit(inputs):
    """The room sensor's own freshness (learned cadence or plausible silence)."""
    limit = inputs.get("room_fresh_s")
    return limit if _finite(limit, 1, 6 * 3600) else cadence.BOOTSTRAP_FRESH_S


def compact_row(stamp, temperature, inputs):
    mode = inputs.get("mode")
    report = inputs.get("room_reported_at", stamp)
    # An idle device may be ineligible for a start, yet its measured off
    # period is useful for cooling. "off" always breaks a heating window.
    action = inputs.get("hvac_action")
    if (
        any(inputs.get(k) for k in ("paused", "defrost", "startup", "readback_failed"))
        or (mode == "off" and action not in (None, "off", "idle"))
        or (
            mode != "off"
            and (
                inputs.get("excluded")
                or inputs.get("hvac_action", "heating") != "heating"
            )
        )
        or not _finite(report, stamp - _report_limit(inputs), stamp)
    ):
        mode = None
    return [stamp, temperature, mode, inputs.get("setpoint_c")]


def _rows(rows, now):
    if not isinstance(rows, list) or len(rows) > MAX_TRAIN:
        raise ValueError("Invalid history size")
    previous = -1
    result = deque(maxlen=MAX_TRAIN)
    for stamp, value, mode, target in rows:
        if not (
            _finite(stamp, 0, now)
            and stamp > previous
            and _finite(value, -50, 70)
            and mode
            in (
                "heat",
                "off",
                "cool",
                "auto",
                "dry",
                "heat_cool",
                "fan_only",
                None,
                "unknown",
                "unavailable",
            )
            and (target is None or _finite(target, -50, 100))
        ):
            raise ValueError("Invalid room history")
        previous = stamp
        if stamp >= now - WEEK:
            result.append([stamp, value, mode, target])
    return result


def _references(curve):
    """Fixed-condition comparisons are diagnostics, never actual equipment requests."""
    if not isinstance(curve, list) or len(curve) > 64:
        raise ValueError("Invalid reference size")
    output = []
    for row in curve:
        if not isinstance(row, dict) or not _finite(row.get("outdoor_c"), -60, 60):
            raise ValueError("Invalid reference")
        item = {"outdoor_c": row["outdoor_c"]}
        for key, lo, hi in (
            ("power_w", 0, 100000),
            ("delta_15_k", -10, 10),
            ("off_loss_k_h", 0, 10),
        ):
            if key in row:
                if not _finite(row[key], lo, hi):
                    raise ValueError("Invalid reference value")
                item[key] = row[key]
        output.append(item)
    return output


def _read_seed(path):
    if not path.is_file():
        return None
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Oversized history file")
    return json.loads(path.read_bytes())


class Learning:
    def __init__(self, hass, entry, models):
        self.hass = hass
        self.entry = entry
        self.models = models
        self.units = {unit["climate"]: unit for unit in entry.data["units"]}
        self.rows = {key: deque(maxlen=MAX_TRAIN) for key in models}
        self.reference = {}
        self.cycles = CycleObserver()
        self.failed = False
        self.reports = {}
        self.sources = {}
        self.imported = {}
        self.last_save = None
        self.lock = asyncio.Lock()
        self.writable = False
        self.storage = store(hass, entry.entry_id)
        self.seed = Path(hass.config.path("climatiq_import", entry.entry_id + ".json"))

    def _restore(self, snapshot, now, first):
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("schema") != 1
            or not isinstance(snapshot.get("rooms"), dict)
            or snapshot.get("entry_id") != self.entry.entry_id
        ):
            if first:
                raise ValueError("Wrong checkpoint")
            return False
        if not first:
            self.cycles.restore(snapshot.get("short_cycles"), self.units, now)
        rooms = snapshot["rooms"]
        if first and set(rooms) != set(self.units):
            raise ValueError("Seed does not match installation")
        decoded = {}
        for key, unit in self.units.items():
            room = rooms.get(key)
            if not room or room.get("fingerprint") != fingerprint(
                self.entry.data, unit
            ):
                if first:
                    raise ValueError("Sensor mapping changed")
                continue
            try:
                count = room.get("imported", 0)
                if type(count) is not int or not 0 <= count <= MAX_TRAIN:
                    raise ValueError("Invalid import count")
                decoded[key] = (
                    restore_model(room["model"], now),
                    _rows(room["history"], now),
                    _references(room.get("reference", [])),
                    count,
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                if first:
                    raise
                _LOGGER.warning(
                    "Skipping invalid or expired thermal checkpoint for %s", key
                )
        for key, (model, rows, curve, count) in decoded.items():
            self.models[key] = model
            self.rows[key] = rows
            self.reference[key] = curve
            self.imported[key] = count
            self.sources[key] = "imported" if first else "restored"
        return True

    async def load(self):
        try:
            snapshot = await self.storage.async_load()
            first = snapshot is None
            if first:
                snapshot = await self.hass.async_add_executor_job(_read_seed, self.seed)
            if snapshot is not None:
                valid = await self.hass.async_add_executor_job(
                    self._restore, snapshot, dt_util.utcnow().timestamp(), first
                )
                if not valid:
                    backup = store(self.hass, self.entry.entry_id, rejected=True)
                    await backup.async_save(snapshot)
                    self.sources.update(
                        dict.fromkeys(self.units, "checkpoint_mismatch")
                    )
                    _LOGGER.warning(
                        "Saved incompatible thermal checkpoint as %s", backup.key
                    )
            self.writable = True
            if first and snapshot is not None:
                await self.save(force=True)
        except Exception:
            _LOGGER.exception("Thermal history unavailable. Original file preserved")

    def record(self, key, at, value, inputs):
        rows = self.rows[key]
        if not _finite(value, -50, 70) or (rows and rows[-1][0] // 300 >= at // 300):
            return
        while rows and rows[0][0] < at - WEEK:
            rows.popleft()
        report = inputs.get("room_reported_at", at)
        if _finite(
            report, at - _report_limit(inputs), at
        ) and report > self.reports.get(key, -1):
            self.reports[key] = report
        else:
            inputs = {**inputs, "excluded": True}
        rows.append(compact_row(at, value, inputs))

    def diagnostics(self, key, outdoor):
        curve = self.reference.get(key)
        closest = None
        if curve and _finite(outdoor, -60, 60):
            point = min(curve, key=lambda row: abs(row["outdoor_c"] - outdoor))
            if abs(point["outdoor_c"] - outdoor) <= 1.5:
                closest = point
        return {
            "thermal_history": self.sources.get(key, "new"),
            "thermal_imported_samples": self.imported.get(key, 0),
            "thermal_storage": "available"
            if self.writable and not self.failed
            else "unavailable",
            "historical_reference": closest,
        }

    def _snapshot(self):
        rooms = {}
        for key, unit in self.units.items():
            if not self.rows[key]:
                continue
            rooms[key] = {
                "fingerprint": fingerprint(self.entry.data, unit),
                "model": dump_model(self.models[key]),
                "history": list(self.rows[key]),
                "reference": self.reference.get(key, []),
                "imported": self.imported.get(key, 0),
            }
        return {
            "schema": 1,
            "entry_id": self.entry.entry_id,
            "rooms": rooms,
            # Records are replaced, never changed, so a shallow copy is safe.
            **({"short_cycles": dict(self.cycles.state)} if self.cycles.state else {}),
        }

    async def save(self, *_, force=False):
        if not self.writable:
            return
        async with self.lock:
            now = dt_util.utcnow().timestamp()
            if (
                not force
                and self.last_save is not None
                and 0 <= now - self.last_save < 1800
            ):
                return
            try:
                snapshot = await self.hass.async_add_executor_job(self._snapshot)
                if snapshot["rooms"] or "short_cycles" in snapshot:
                    await self.storage.async_save(snapshot)
                self.failed = False
                self.last_save = now
            except Exception:
                self.failed = True
                _LOGGER.exception("Failed to save thermal checkpoint")
