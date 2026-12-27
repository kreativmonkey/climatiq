"""Small readings of profiles, devices and seed files. Standard library only."""

import json

# Local comfort feedback is grouped into blocks of this many hours.
BUCKET_HOURS = 3
# ClimateEntityFeature.FAN_MODE
FAN_MODE_FEATURE = 8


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


def _read_seed(path):
    if not path.is_file():
        return None
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Oversized history file")
    return json.loads(path.read_bytes())
