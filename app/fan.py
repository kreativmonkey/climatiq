"""Pure upward fan advice; the caller owns heating, speed and permission checks.

Evidence ends at the newest sample (age <=300s), contains at least three
readings, and reaches back to the first reading >=586s older (two 293s
intervals tolerate reporting jitter around ten minutes). Gaps must be <=310s.
Older history is validated but does not influence this observation window.
Assist requires every window reading below min, target >=max, net warming
<=0.04K, and a nonwarming final interval. Explore requires every reading at
least 0.25K inside both boundaries and in the lower half, target >= every
reading, and a total temperature range <=0.04K. No control writes or state.
"""

import math

FIELDS = {"min_c", "max_c", "setpoint_c", "samples", "assist", "explore"}
EPSILON = 1e-9


def _number(value):
    if type(value) not in (int, float):
        raise ValueError("Expected finite numeric values")
    try:
        value = float(value)
    except OverflowError as exc:
        raise ValueError("Number outside bounds") from exc
    if not math.isfinite(value):
        raise ValueError("Expected finite numeric values")
    return value


def _temperature(value):
    value = _number(value)
    if not -273.15 <= value <= 1000:
        raise ValueError("Temperature outside bounds")
    return value


def _result(action, reason):
    return {"action": action, "reason": reason}


def plan(payload):
    """Validate the exact payload and return assist, explore or hold advice.

    Samples must be lists [age_seconds, temperature_c], oldest first, with
    unique strictly descending ages in 0..3600; at most 240 are accepted.
    Empty/insufficient evidence holds; malformed evidence raises ValueError.
    """
    if type(payload) is not dict or set(payload) != FIELDS:
        raise ValueError("Unexpected payload fields")
    low, high, target = (
        _temperature(payload[key]) for key in ("min_c", "max_c", "setpoint_c")
    )
    if low >= high:
        raise ValueError("Comfort band must increase")
    if any(type(payload[key]) is not bool for key in ("assist", "explore")):
        raise ValueError("Flags must be booleans")
    raw = payload["samples"]
    if type(raw) is not list or len(raw) > 240:
        raise ValueError("Expected at most 240 samples")
    samples = []
    previous_age = 3601
    for pair in raw:
        if type(pair) is not list or len(pair) != 2:
            raise ValueError("Expected age and temperature pairs")
        age, temperature = _number(pair[0]), _temperature(pair[1])
        if not 0 <= age <= 3600 or age >= previous_age:
            raise ValueError("Ages must be unique and descending in 0..3600")
        samples.append((age, temperature))
        previous_age = age
    if len(samples) < 3:
        return _result("hold", "insufficient_evidence")
    newest = samples[-1][0]
    if newest > 300:
        return _result("hold", "stale_evidence")
    start = len(samples) - 1
    while start > 0 and samples[start][0] - newest < 586:
        start -= 1
    window = samples[start:]
    if len(window) < 3 or window[0][0] - newest < 586:
        return _result("hold", "short_observation")
    if any(a[0] - b[0] > 310 for a, b in zip(window, window[1:])):
        return _result("hold", "evidence_gap")
    temperatures = [sample[1] for sample in window]
    first, latest = temperatures[0], temperatures[-1]
    if (
        payload["assist"]
        and target >= high
        and all(value < low for value in temperatures)
        and latest - first <= 0.04 + EPSILON
        and latest <= temperatures[-2]
    ):
        return _result("assist", "stalled_below_comfort")
    if (
        payload["explore"]
        and all(
            low < value < high
            and value - low >= 0.25
            and high - value >= 0.25
            and value <= (low + high) / 2
            and value <= target
            for value in temperatures
        )
        and max(temperatures) - min(temperatures) <= 0.04 + EPSILON
    ):
        return _result("explore", "stable_lower_comfort")
    return _result("hold", "conditions_not_met")
