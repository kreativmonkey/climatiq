"""Shareable diagnostics. Text is redacted unless its field is known to be harmless."""

from collections.abc import Mapping
from datetime import date, datetime
from enum import Enum
import math
import re

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

REDACTED = "**REDACTED**"
HISTORY_S = 48 * 3600
ENTITY = re.compile(r"([a-z][a-z_]*)\.[a-z0-9_]+")
NUMBER = re.compile(r"-?\d{1,9}(\.\d+)?%?")
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[T ][\d:.]+(Z|[+-]\d\d:?\d\d)?")
CODE = re.compile(r"[a-z0-9_+/]*")
# Addresses and serial numbers, wherever they appear.
IDENTIFIER = re.compile(
    r"://|@|\d+(\.\d+){3}|([0-9a-f]{2}[:-]){5}|[0-9a-f]{12}", re.IGNORECASE
)
DOMAINS = {"binary_sensor", "climate", "input_boolean", "sensor", "switch", "weather"}
STATES = {
    "heat",
    "off",
    "cool",
    "auto",
    "dry",
    "heat_cool",
    "fan_only",
    "on",
    "none",
    "quiet",
    "unknown",
    "unavailable",
}
# Anything that tells when nobody is home. Always hidden, so that the redaction
# itself says nothing: an absence lowers the comfort band and plans the return.
ABSENCE = {
    "away",
    "occupancy_plan",
    # The active preset can be "away". The available presets stay readable.
    "preset_mode",
    "return_band",
    "return_bands",
    "return_ts",
    "resume_ts",
    "mpc_plan",
    "mpc_target_c",
}
# Fields whose text ClimatIQ or Home Assistant chooses. Other text is redacted.
CODES = {
    "basis",
    "action",
    "actual",
    "automation_reason",
    "automation_state",
    "building_status",
    "compressor_source",
    "compressor_state",
    "context",
    "cost_status",
    "day_horizon",
    "day_horizon_basis",
    "day_horizon_reason",
    "defrost_source",
    "defrost_state",
    "device_class",
    "economic_status",
    "error",
    "extract_basis",
    "horizon_fallback",
    "hvac_action",
    "input_issue",
    "kind",
    "last_result",
    "mode",
    "model_reset",
    "outcome",
    "pattern",
    "phase",
    "platform",
    "preview_reason",
    "reason",
    "reasons",
    "relay",
    "response_target",
    "result",
    "selected_model",
    "selection_attention",
    "shadow_state",
    "silence",
    "source_status",
    "sources",
    "start_answers",
    "state_class",
    "status",
    "stop_answers",
    "sub_reason",
    "thermal_history",
    "thermal_optional_inputs",
    "thermal_status",
    "thermal_storage",
    "tracking",
}
# Labels chosen by the device manufacturer, needed to reproduce fan control.
MODES = ("fan_modes", "preset_modes", "swing_modes")
LABELS = {
    *MODES,
    "fan_mode",
    "swing_mode",
    "label",
    "unit_of_measurement",
    "manufacturer",
    "model",
}
CAPABILITIES = (
    "hvac_modes",
    "fan_modes",
    "preset_modes",
    "swing_modes",
    "min_temp",
    "max_temp",
    "target_temp_step",
    "supported_features",
    "temperature",
    "current_temperature",
    "fan_mode",
    "preset_mode",
    "swing_mode",
    "hvac_action",
    "assumed_state",
    "restored",
    "device_class",
    "state_class",
    "unit_of_measurement",
)


class _Redactor:
    """Replace entities by stable aliases and copy only harmless values."""

    def __init__(self, labels=()):
        self.words = STATES | set(labels)
        self.aliases = {}

    def alias(self, text, kind):
        if text not in self.aliases:
            number = sum(a.startswith(kind + "_") for a in self.aliases.values()) + 1
            self.aliases[text] = f"{kind}_{number}"
        return self.aliases[text]

    def text(self, value, field=None):
        """field is the closest enclosing key with a known kind of text."""
        if TIMESTAMP.fullmatch(value):
            return value
        if match := ENTITY.fullmatch(value):
            domain = match[1]
            return self.alias(value, domain if domain in DOMAINS else "entity")
        if IDENTIFIER.search(value):
            return REDACTED
        if (
            value in self.words
            or NUMBER.fullmatch(value)
            or field in LABELS
            or (field in CODES and CODE.fullmatch(value))
        ):
            return value
        # Learned records join an entity and its settings: "climate.a:20%>40%:1".
        parts = re.split(r"([:>|])", value)
        if len(parts) > 1:
            parts = [p if p in ("", ":", ">", "|") else self.text(p) for p in parts]
            if REDACTED not in parts:
                return "".join(parts)
        return REDACTED

    def key(self, value):
        if re.fullmatch(r"[a-z][a-z0-9_]*", value) and not IDENTIFIER.search(value):
            return value
        text = self.text(value)
        # Distinct hidden keys must not overwrite each other.
        return self.alias(value, "key") if text == REDACTED else text

    def copy(self, value, field=None):
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, Enum):
            return self.copy(value.value, field)
        if isinstance(value, int):
            return int(value)
        if isinstance(value, float):
            return float(value) if math.isfinite(value) else None
        if isinstance(value, str):
            return self.text(value, field)
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, Mapping):
            return {
                self.key(str(key)): REDACTED
                if key in ABSENCE
                else self.copy(item, key if key in CODES | LABELS else field)
                for key, item in value.items()
            }
        if isinstance(value, (set, frozenset)):
            return sorted((self.copy(item, field) for item in value), key=str)
        if hasattr(value, "__iter__"):
            return [self.copy(item, field) for item in value]
        return REDACTED


def _entities(value):
    """Configured entities in a stable order, wherever the options nest them."""
    if isinstance(value, str):
        if ENTITY.fullmatch(value):
            yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _entities(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _entities(item)


ABSENT = {"state": None, "reported_s_ago": None}


def _source(hass, entity):
    state = hass.states.get(entity)
    registry = er.async_get(hass).async_get(entity)
    device = (
        dr.async_get(hass).async_get(registry.device_id)
        if registry and registry.device_id
        else None
    )
    now = dt_util.utcnow()
    return {
        "platform": registry.platform if registry else None,
        "manufacturer": device.manufacturer if device else None,
        "model": device.model if device else None,
        "state": state.state if state else None,
        "reported_s_ago": round((now - state.last_reported).total_seconds())
        if state
        else None,
        "attributes": {
            key: state.attributes[key]
            for key in CAPABILITIES
            if key in state.attributes
        }
        if state
        else {},
    }


def _rooms(data):
    """The band and its verdict change during an absence. "mpc" has the decision."""
    return [
        {
            key: REDACTED if key in ("min_c", "max_c", "comfort") else value
            for key, value in room.items()
            if key != "mpc_decision"
        }
        for room in data or ()
    ]


def _recovery(metrics):
    """Without running recoveries, which start when somebody returns."""
    zones = metrics.get("zones", {})
    return {
        **{k: v for k, v in metrics.items() if k != "pending"},
        "zones": {
            probe: {k: v for k, v in zone.items() if k != "pending"}
            for probe, zone in zones.items()
        },
    }


def _native(native):
    return {
        "running": native.running,
        "online": native.online,
        "state": native.data,
        "fan": native.fan.diagnostics,
        "economic_status": native.economic_status,
    }


def _mpc(mpc):
    # Planned consumption would show the return from an absence.
    # The usual use of a room would show when nobody is there.
    planned = ("power_w", "energy_kwh", "cost_eur", "room_use")
    return {
        "decision": {k: v for k, v in mpc.diagnostics.items() if k not in planned},
        "samples": mpc.model.get("samples", 0),
        "imported": mpc.imported,
        "errors": mpc.response_metrics,
        "device_response": mpc.device_response,
        "fan_response": mpc.fan_response,
        "fan_feedback": mpc.fan_feedback,
        "forecast": {k: v for k, v in mpc.forecast.items() if k not in planned},
    }


def _history(learning):
    """Rows of [unix time, room °C, mode, setpoint °C]. A worker may append."""
    since = dt_util.utcnow().timestamp() - HISTORY_S
    return {
        entity: [row for row in list(rows) if row[0] >= since]
        for entity, rows in learning.rows.items()
    }


async def async_get_config_entry_diagnostics(hass, entry):
    entities = list(dict.fromkeys(_entities(entry.data)))
    presence = {e for u in entry.data.get("units", ()) for e in u.get("activity", ())}
    states = [state for entity in entities if (state := hass.states.get(entity))]
    redactor = _Redactor(
        label
        for state in states
        for key in MODES
        for label in state.attributes.get(key) or ()
        if isinstance(label, str)
    )
    for entity in entities:
        redactor.text(entity)

    sections = {
        "config": lambda: entry.data,
        # Whether someone is in a room right now is nobody else's business.
        "sources": lambda: {
            e: {**_source(hass, e), **(ABSENT if e in presence else {})}
            for e in entities
        },
    }
    # A failed setup is exactly when a report is needed.
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None:
        error = coordinator.last_exception
        sections |= {
            "update": lambda: {
                "success": coordinator.last_update_success,
                "error": type(error).__name__.lower() if error else None,
            },
            "rooms": lambda: _rooms(coordinator.data),
            "plant": lambda: coordinator.activity,
            "ventilation": lambda: coordinator.ventilation,
            "input_quality": lambda: coordinator.input_quality,
            "energy_plan": lambda: coordinator.planning.summary,
            "history_48h": lambda: _history(coordinator.learning),
        }
        if coordinator.native:
            sections["native"] = lambda: _native(coordinator.native)
            if coordinator.native.mpc:
                sections["mpc"] = lambda: _mpc(coordinator.native.mpc)
        if coordinator.habitat:
            sections["recovery"] = lambda: _recovery(
                coordinator.habitat.recovery_metrics
            )
        if coordinator.reference:
            sections["reference"] = lambda: coordinator.reference.data

    result = {}
    for name, read in sections.items():
        try:
            result[name] = redactor.copy(read())
        except Exception as exc:  # One broken section must not hide the others.
            result[name] = {"unavailable": type(exc).__name__}
    return result
