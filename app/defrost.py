"""Expected electrical defrost losses, nach Akkudoktor-EOS frost_physics, Apache-2.0."""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class DefrostConfig:
    rate_per_run_h: float = 0.58
    full_below_c: float = 1.0
    zero_at_c: float = 5.0
    humidity_start_pct: float = 80.0
    humidity_full_pct: float = 100.0
    energy_per_event_wh: float = 290.0
    expected_events_threshold: float = 0.5
    running_power_w: float = 100.0
    measured_drop_fraction: float = 0.4
    measured_min_drop_w: float = 200.0
    humidity_entity: str | None = None

    def __post_init__(self):
        for key, value in vars(self).items():
            if key != "humidity_entity" and (
                type(value) not in (int, float) or not isfinite(value)
            ):
                raise ValueError(f"{key} must be a finite number")
        for key in (
            "rate_per_run_h",
            "energy_per_event_wh",
            "expected_events_threshold",
            "running_power_w",
            "measured_min_drop_w",
        ):
            if getattr(self, key) < 0:
                raise ValueError(f"{key} must be nonnegative")
        if not self.full_below_c < self.zero_at_c:
            raise ValueError("full_below_c must precede zero_at_c")
        if not 0 <= self.humidity_start_pct < self.humidity_full_pct <= 100:
            raise ValueError("humidity thresholds must increase in [0, 100]")
        if not 0 < self.measured_drop_fraction < 1:
            raise ValueError("measured_drop_fraction must be between 0 and 1")
        entity = self.humidity_entity
        if entity is not None and (
            not isinstance(entity, str)
            or not entity.startswith("sensor.")
            or entity == "sensor."
        ):
            raise ValueError("humidity_entity must be a sensor entity ID")


def parse_defrost(raw: dict) -> DefrostConfig:
    try:
        return DefrostConfig(**raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"experiment.selection.defrost: {exc}") from exc


def defrost_rate_per_run_h(
    tout_c: float, rh_pct: float | None, cfg: DefrostConfig
) -> float:
    """Expected events per compressor running hour. Unknown humidity assumes saturation."""
    zone = (cfg.zero_at_c - tout_c) / (cfg.zero_at_c - cfg.full_below_c)
    gate = (
        1.0
        if rh_pct is None
        else (rh_pct - cfg.humidity_start_pct)
        / (cfg.humidity_full_pct - cfg.humidity_start_pct)
    )
    return cfg.rate_per_run_h * max(0.0, min(1.0, zone)) * max(0.0, min(1.0, gate))


def expected_defrost_energy_wh(
    tout_c: float, rh_pct: float | None, run_hours: float, cfg: DefrostConfig
) -> float:
    return (
        defrost_rate_per_run_h(tout_c, rh_pct, cfg)
        * run_hours
        * cfg.energy_per_event_wh
    )
