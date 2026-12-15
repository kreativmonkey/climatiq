"""Observational room forecasts, without commands, storage or external libraries.

Direct 30/60-minute ridge regressions learn temperature changes from five-minute
observations. Every forecast is frozen at its origin, scored before training on
its outcome, and compared on identical, non-overlapping validation windows.
This estimates observed operation, not the causal effect of a proposed command.
Learning and validation can be snapshotted with thermal_store; buffers are bounded.
"""

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import math

INTERVAL = 300
TOLERANCE = 60
HORIZONS = (30, 60)
MIN_TRAIN = 48
MIN_VALIDATION = 12
MAX_TRAIN = 2016  # Seven days of five-minute observations per horizon.
MAX_VALIDATION = 96
OPTIONAL_INPUTS = (
    "outdoor_c",
    "power_w",
    "humidity_pct",
    "ventilation_flow_m3_h",
    "supply_c",
    "extract_c",
)


def unavailable_forecast(status="missing_temperature"):
    """Use the same nullable attribute contract for missing data and model errors."""
    return {
        "thermal_forecast_30_c": None,
        "thermal_forecast_60_c": None,
        "thermal_status": status,
        "thermal_quality": {},
        "thermal_optional_inputs": [],
        "thermal_observed_at": None,
    }


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _scaled(value, scale):
    return max(-10.0, min(10.0, value / scale))


class _Ridge:
    """Rolling sufficient statistics; fixed scaling never looks into the future."""

    def __init__(self):
        self.rows = deque()
        self.gram = []
        self.rhs = []

    def add(self, features, target):
        if not self.gram:
            self.gram = [[0.0] * len(features) for _ in features]
            self.rhs = [0.0] * len(features)
        if len(self.rows) == MAX_TRAIN:
            self._update(*self.rows.popleft(), -1)
        self.rows.append((features, target))
        self._update(features, target, 1)

    def _update(self, features, target, sign):
        for i, left in enumerate(features):
            self.rhs[i] += sign * left * target
            for j, right in enumerate(features):
                self.gram[i][j] += sign * left * right

    def predict(self, features):
        if len(self.rows) < MIN_TRAIN:
            return None
        # Cholesky solve of the positive-definite ridge normal equations.
        size = len(features)
        lower = [[0.0] * size for _ in features]
        for i in range(size):
            for j in range(i + 1):
                value = self.gram[i][j] + (1.0 if i == j else 0.0)
                value -= sum(lower[i][k] * lower[j][k] for k in range(j))
                if i == j:
                    if value <= 0 or not math.isfinite(value):
                        return None
                    lower[i][j] = math.sqrt(value)
                else:
                    lower[i][j] = value / lower[j][j]
        forward = [0.0] * size
        weights = [0.0] * size
        for i in range(size):
            forward[i] = (
                self.rhs[i] - sum(lower[i][j] * forward[j] for j in range(i))
            ) / lower[i][i]
        for i in reversed(range(size)):
            weights[i] = (
                forward[i] - sum(lower[j][i] * weights[j] for j in range(i + 1, size))
            ) / lower[i][i]
        result = sum(
            weight * value for weight, value in zip(weights, features, strict=True)
        )
        return result if math.isfinite(result) and abs(result) <= 10 else None


@dataclass(frozen=True)
class _Origin:
    at: float
    bin_at: float
    temperature: float
    base: tuple
    optional: tuple
    baseline_prediction: float | None
    optional_prediction: float | None
    available: tuple


class ThermalModel:
    """One independent, bounded model per room; observe from one worker at a time."""

    def __init__(self):
        self.models = {h: (_Ridge(), _Ridge()) for h in HORIZONS}
        self.pending = {h: deque() for h in HORIZONS}
        self.validation = {h: deque(maxlen=MAX_VALIDATION) for h in HORIZONS}
        self.last_scored = {h: -math.inf for h in HORIZONS}
        self.previous = None
        self.cached = None
        self.issued_at = None
        self.reported_at = None
        self.input_signature = None
        self.cached_predictions = {}
        self.last_observed_at = None

    def _features(self, temperature, inputs, trend):
        setpoint = inputs.get("setpoint_c")
        mode = {"heat": 1.0, "cool": -1.0}.get(inputs.get("mode"), 0.0)
        base = (
            1.0,
            _scaled(temperature - 20, 10),
            _scaled(trend, 4),
            mode,
            _scaled(setpoint - temperature, 10) if _number(setpoint) else 0.0,
        )
        optional = list(base)
        scales = (20, 5000, 100, 500, 20, 20)
        available = []
        for name, scale in zip(OPTIONAL_INPUTS, scales, strict=True):
            value = inputs.get(name)
            present = _number(value)
            if present:
                available.append(name)
                if name in ("outdoor_c", "supply_c", "extract_c"):
                    value -= temperature
            optional.extend((_scaled(value, scale) if present else 0.0, float(present)))
        ventilation = all(
            name in available
            for name in ("ventilation_flow_m3_h", "supply_c", "extract_c")
        )
        heat = (
            inputs["ventilation_flow_m3_h"] * (inputs["supply_c"] - inputs["extract_c"])
            if ventilation
            else 0.0
        )
        optional.extend((_scaled(heat, 10000), float(ventilation)))
        return base, tuple(optional), available

    def _mature(self, at, bin_at, temperature, horizon):
        pending = self.pending[horizon]
        while pending and bin_at >= pending[0].bin_at + horizon * 60:
            origin = pending.popleft()
            if (
                bin_at != origin.bin_at + horizon * 60
                or abs(at - origin.at - horizon * 60) > TOLERANCE
            ):
                continue
            if (
                origin.baseline_prediction is not None
                and origin.at - self.last_scored[horizon] >= horizon * 60
            ):
                self.validation[horizon].append(
                    (
                        origin.at,
                        abs(temperature - origin.temperature),
                        abs(temperature - origin.baseline_prediction),
                        abs(temperature - origin.optional_prediction)
                        if origin.optional_prediction is not None
                        else None,
                        origin.available,
                    )
                )
                self.last_scored[horizon] = origin.at
            target = temperature - origin.temperature
            for model, features in zip(
                self.models[horizon], (origin.base, origin.optional), strict=True
            ):
                model.add(features, target)

    def _quality(self, horizon, base_prediction, optional_prediction, available):
        rows = self.validation[horizon]
        count = len(rows)
        persistence, baseline = (
            sum(row[i] for row in rows) / count if count else None for i in (1, 2)
        )
        paired = [
            row for row in rows if row[3] is not None and row[4] == tuple(available)
        ]
        optional_count = len(paired)
        optional_persistence, optional_baseline, optional = (
            sum(row[i] for row in paired) / optional_count if optional_count else None
            for i in (1, 2, 3)
        )
        selected = "persistence"
        if count >= MIN_VALIDATION:
            if base_prediction is not None and baseline < persistence * 0.98:
                selected = "baseline"
            if (
                available
                and optional_count >= MIN_VALIDATION
                and optional_prediction is not None
                and optional
                < min(
                    optional_persistence,
                    optional_baseline
                    if base_prediction is not None
                    else optional_persistence,
                )
                * 0.98
            ):
                selected = "optional"
        return {
            "selected_model": selected,
            "status": "warming_up" if count < MIN_VALIDATION else "validated",
            "training_samples": len(self.models[horizon][0].rows),
            "validation_samples": count,
            "optional_validation_samples": optional_count,
            "mae_persistence_c": persistence,
            "mae_baseline_c": baseline,
            "mae_optional_c": optional,
            "mae_optional_persistence_c": optional_persistence,
            "mae_optional_baseline_c": optional_baseline,
            "skill_baseline_vs_persistence": (
                1 - baseline / persistence
                if persistence and baseline is not None
                else None
            ),
            "skill_optional_vs_persistence": (
                1 - optional / optional_persistence
                if optional_persistence and optional is not None
                else None
            ),
            "optional_gain_vs_baseline": (
                1 - optional / optional_baseline
                if optional_baseline and optional is not None
                else None
            ),
            "validation_origin_start": rows[0][0] if rows else None,
            "validation_origin_end": rows[-1][0] if rows else None,
        }

    def _held(self, inputs, signature):
        """Keep the old forecast origin, not predictions using changed inputs."""
        available = [name for name in OPTIONAL_INPUTS if _number(inputs.get(name))]
        result = {
            **self.cached,
            "thermal_status": "held",
            "thermal_optional_inputs": available,
            "thermal_quality": {},
        }
        for horizon, (
            temperature,
            baseline,
            optional,
        ) in self.cached_predictions.items():
            if signature[:2] != self.input_signature[:2]:
                baseline = None
            if signature != self.input_signature:
                optional = None
            # Returning to the old value cannot erase an intervening outage or
            # mode change. Only a fresh room observation renews these forecasts.
            self.cached_predictions[horizon] = (temperature, baseline, optional)
            quality = self._quality(horizon, baseline, optional, available)
            forecast = {
                "persistence": temperature,
                "baseline": baseline,
                "optional": optional,
            }[quality["selected_model"]]
            result[f"thermal_forecast_{horizon}_c"] = round(forecast, 3)
            result["thermal_quality"][str(horizon)] = quality
        return result

    def observe(self, at, temperature, inputs):
        """Observe an UTC epoch timestamp and return serializable room attributes."""
        signature = (
            inputs.get("mode"),
            *(
                inputs.get(name) if _number(inputs.get(name)) else None
                for name in ("setpoint_c", *OPTIONAL_INPUTS)
            ),
        )
        if not _number(at) or not _number(temperature):
            # Missing polls are not observations. Keep history and pending origins;
            # only a missing target bin expires that particular validation label.
            if (
                _number(at)
                and inputs.get("hold_last_forecast") is True
                and self.previous is not None
                and self.cached is not None
                and 0 <= at - self.issued_at <= INTERVAL
            ):
                return self._held(inputs, signature)
            return unavailable_forecast()
        if self.last_observed_at is not None and at < self.last_observed_at:
            return unavailable_forecast("clock_reversed")
        bin_at = at // INTERVAL * INTERVAL
        trend = 0.0
        new_bin = True
        if self.previous is not None:
            elapsed = at - self.previous[0]
            if at < self.issued_at:
                return unavailable_forecast("clock_reversed")
            previous_bin = self.previous[0] // INTERVAL * INTERVAL
            if bin_at == previous_bin:
                new_bin = False
                report = inputs.get("room_reported_at")
                if (
                    not _number(report) or report == self.reported_at
                ) and signature == self.input_signature:
                    return self.cached
            if elapsed > 0 and bin_at - previous_bin <= INTERVAL:
                trend = (temperature - self.previous[1]) * 3600 / elapsed
        base, optional, available = self._features(temperature, inputs, trend)
        result = {
            "thermal_status": "observing",
            "thermal_observed_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
            "thermal_optional_inputs": available,
            "thermal_quality": {},
        }
        cached_predictions = {}
        for horizon in HORIZONS:
            if new_bin:
                self._mature(at, bin_at, temperature, horizon)
            predictions = []
            for model, features in zip(
                self.models[horizon], (base, optional), strict=True
            ):
                delta = model.predict(features)
                predictions.append(temperature + delta if delta is not None else None)
            quality = self._quality(horizon, *predictions, available)
            cached_predictions[horizon] = (temperature, *predictions)
            forecast = {
                "persistence": temperature,
                "baseline": predictions[0],
                "optional": predictions[1],
            }[quality["selected_model"]]
            result[f"thermal_forecast_{horizon}_c"] = round(forecast, 3)
            result["thermal_quality"][str(horizon)] = quality
            if new_bin:
                self.pending[horizon].append(
                    _Origin(
                        at,
                        bin_at,
                        temperature,
                        base,
                        optional,
                        *predictions,
                        tuple(available),
                    )
                )
        if new_bin:
            self.previous = (at, temperature)
        self.issued_at = at
        self.last_observed_at = at
        self.reported_at = inputs.get("room_reported_at")
        self.input_signature = signature
        self.cached_predictions = cached_predictions
        self.cached = result
        return result
