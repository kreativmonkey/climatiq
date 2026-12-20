"""Paired, prospective thermostat trials. No I/O, training or command channel."""

from collections import deque
from itertools import pairwise
from math import isfinite

from . import reference_plant
from .mpc_learning import STEP
from .reference_report import report

WEEK = 7 * 86400
METER_GAP = STEP
POLL_GAP = 120
ANCHOR_STEPS = 4


def _valid(value, low=0, high=1e12):
    return type(value) in (float, int) and low <= value <= high and isfinite(value)


def _cost(kwh, tariff):
    if tariff is None:
        return None
    price, surplus_kw, export = tariff
    solar = min(surplus_kw * STEP / 3600, kwh)
    return (kwh - solar) * price + solar * export


def _bounds(units):
    bands = {}
    for unit in units:
        probe = unit["temperature"]
        low, high = bands.get(probe, (5, 40))
        bands[probe] = max(low, unit["min_c"]), min(high, unit["max_c"])
    return bands


def _discomfort(rooms, bands):
    """Cold and hot K·h at quarter endpoints. Count shared probes once."""
    cold = hot = 0
    for key, (low, high) in bands.items():
        cold += max(0, low - rooms[key])
        hot += max(0, rooms[key] - high)
    factor = STEP / (3600 * len(bands))
    return cold * factor, hot * factor


class ReferenceRun:
    """Only completed quarters survive a restart. Live inputs are never replayed."""

    def __init__(self, rows=()):
        self.rows = deque(rows, maxlen=WEEK // STEP)
        self.reset()

    def reset(self):
        self.last = None
        self.meters = deque()
        self.pending = None
        self.waiting = None
        self.depth = 0

    def interrupt(self, now, meter):
        """Stop an open trial but settle completed windows independently."""
        if meter is None:
            self.reset()
            return
        self._meter(now, meter)
        self.last = now
        self.depth = 0
        self.pending = None

    def _value(self, at):
        # Cumulative readings support interpolation within a measured bracket.
        # Never extrapolate the last sample to close an interval.
        for (start, a), (end, b) in pairwise(self.meters):
            if start <= at <= end:
                return a + (b - a) * (at - start) / (end - start)
        return None

    def _settle(self):
        if not self.waiting:
            return
        row, tariff = self.waiting
        low = self._value(row["start"])
        high = self._value(row["end"])
        if high is None:
            return
        self.waiting = None
        if low is None or not _valid(high - low, 0, 12.5):
            return
        row.update(actual_kwh=high - low, actual_eur=_cost(high - low, tariff))
        self.rows.append(row)

    def _meter(self, now, measurement):
        ts, energy = measurement
        if not _valid(ts, now - METER_GAP, now) or not _valid(energy):
            self.reset()
            return False
        if self.meters:
            last, value = self.meters[-1]
            if ts == last and value == energy:
                return True
            if ts <= last or ts - last > METER_GAP or energy < value:
                self.reset()
        self.meters.append((ts, energy))
        self._settle()
        while len(self.meters) > 1 and self.meters[1][0] < now - 2 * STEP:
            self.meters.popleft()
        return True

    def _finish(self, frame):
        trial = self.pending
        prediction = trial["prediction"]
        actual = {}
        for unit in frame["units"]:
            key = unit["temperature"]
            if unit["reported_ts"] <= trial["reports"][key]:
                return False
            actual[key] = unit["room_c"]
        bands = trial["bands"]
        cold, hot = _discomfort(actual, bands)
        ref_cold, ref_hot = _discomfort(prediction["reference_rooms"], bands)
        ref = prediction["reference_w"] * STEP / 3600000
        tariff = trial["tariff"]
        row = dict(
            start=trial["start"],
            end=trial["start"] + STEP,
            supported=prediction["supported"],
            actual_cold_kh=cold,
            actual_hot_kh=hot,
            reference_cold_kh=ref_cold,
            reference_hot_kh=ref_hot,
            predicted_kwh=prediction["predicted_w"] * STEP / 3600000,
            reference_kwh=ref,
            reference_eur=_cost(ref, tariff),
            max_eur_kwh=max(abs(tariff[0]), abs(tariff[2])) if tariff else None,
            room_error_k=sum(
                abs(v - prediction["predicted_rooms"][k]) for k, v in actual.items()
            )
            / len(actual),
        )
        self.waiting = row, tariff
        self._settle()
        return True

    def observe(self, model, frame, meter, tariff=None):
        """Freeze both forecasts at origin. Return no actions to the caller."""
        now = frame["ts"]
        if self.last is not None:
            if now <= self.last:
                return
            if now - self.last > POLL_GAP:
                self.reset()
        if not self._meter(now, meter):
            return
        self.last = now
        units = frame["units"]
        bands = _bounds(units)
        if not bands or any(low >= high for low, high in bands.values()):
            self.pending = None
            self.depth = 0
            return
        changed = self.pending is not None and self.pending["bands"] != bands
        if changed and now < self.pending["start"] + STEP:
            self.pending = None
            self.depth = 0
        start = now
        previous = None
        if self.pending:
            start = self.pending["start"] + STEP
            if now < start:
                return
            if (
                now - start <= 60
                and all(_valid(u["reported_ts"], now - STEP, now) for u in units)
                and self._finish(frame)
            ):
                if not changed and self.depth < ANCHOR_STEPS:
                    previous = self.pending["prediction"]["next"]
            else:
                start = now
            self.pending = None
        if self.rows and self.rows[-1]["end"] > start:
            return
        if not frame["power_fresh"] or not all(
            _valid(u["reported_ts"], now - STEP, now) for u in units
        ):
            return
        prediction = reference_plant.forecast(model, frame, previous)
        self.depth = self.depth + 1 if previous else 1
        self.pending = dict(
            prediction=prediction,
            start=start,
            tariff=tariff,
            bands=bands,
            reports={u["temperature"]: u["reported_ts"] for u in units},
        )

    def summary(self, now, issue=None):
        while self.rows and self.rows[0]["start"] < now - WEEK:
            self.rows.popleft()
        result = report(self.rows, now)
        trial = self.pending
        result.update(
            tracking=issue or ("observing" if trial else "waiting"),
            last_interval_end=self.rows[-1]["end"] if self.rows else None,
            settling_meter=self.waiting is not None,
        )
        if trial:
            pred = trial["prediction"]
            result.update(
                interval_start=trial["start"],
                interval_end=trial["start"] + STEP,
                next_reference_w=round(pred["reference_w"], 1),
                next_predicted_w=round(pred["predicted_w"], 1),
                next_supported=pred["supported"],
                anchor_step=self.depth,
                reference_rooms=pred["reference_rooms"],
            )
        return {
            key: round(value, 6) if isinstance(value, float) else value
            for key, value in result.items()
        }
