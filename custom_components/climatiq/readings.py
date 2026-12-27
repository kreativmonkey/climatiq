"""Small readings of profiles, devices and seed files. Standard library only."""

from datetime import datetime
import json
import re

# Local comfort feedback is grouped into blocks of this many hours.
BUCKET_HOURS = 3
# ClimateEntityFeature.FAN_MODE
FAN_MODE_FEATURE = 8
# ClimateEntityFeature.TARGET_TEMPERATURE
TARGET_TEMPERATURE_FEATURE = 1
_ENTITY_ID = re.compile(r"^(?!.+__)(?!_)[\da-z_]+(?<!_)\.(?!_)[\da-z_]+(?<!_)$")


def entity_id(value, domain):
    """Whether value is a valid entity ID of this domain."""
    return (
        isinstance(value, str)
        and value.startswith(domain + ".")
        and _ENTITY_ID.match(value) is not None
    )


def climate_id(value):
    return entity_id(value, "climate")


def fan_window(config, local, remaining=0):
    """Whether the local time, plus remaining seconds, is within fan hours."""
    start, end = config.get("fan_start_hour", 8), config.get("fan_end_hour", 20)
    return (
        type(start) is int
        and type(end) is int
        and 0 <= start <= local.hour < end <= 24
        and local.hour * 3600 + local.minute * 60 + local.second + remaining
        <= end * 3600
    )


def _trend(samples):
    age, value = samples[-1]
    for earlier, before in samples:
        if 60 <= earlier - age <= 900:
            return max(-1.5, min(1.5, (value - before) * 900 / (earlier - age)))
    return 0.0


def _modes(device):
    if not device or device.state != "heat":
        return None
    attrs = device.attributes
    features = attrs.get("supported_features")
    if (
        not isinstance(features, int)
        or not features & FAN_MODE_FEATURE
        or attrs.get("assumed_state")
        or attrs.get("restored")
    ):
        return None
    return attrs.get("fan_modes")


def without_cadence(unit):
    """Unit without cadence fields, and without the synthetic age-0 sample
    that only means something together with silence="plausible"."""
    stripped = {
        k: v for k, v in unit.items() if k not in ("report_interval_s", "silence")
    }
    samples = unit.get("samples")
    if unit.get("silence") == "plausible" and samples and samples[-1][0] == 0:
        stripped["samples"] = samples[:-1]
    return stripped


def timestamp(value):
    """An aware ISO timestamp, else None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _read_seed(path):
    if not path.is_file():
        return None
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Oversized history file")
    return json.loads(path.read_bytes())
