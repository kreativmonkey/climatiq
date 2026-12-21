"""Prospective, observational scoring of absence recovery time.

Only JSON-compatible, bounded counters and one pending event per probe are kept.
The forecast uses the planner's learned first-order loss and recovery capacity.
"""

from math import isfinite, log

MAX_MINUTES = 480
MAX_GAP = 1800


def _number(value, low, high):
    return type(value) in (int, float) and isfinite(value) and low <= value <= high


def _forecast(room, target, outdoor, loss, heat):
    equilibrium = outdoor + heat / loss
    if equilibrium <= target:
        return None
    minutes = -60 * log((equilibrium - target) / (equilibrium - room)) / loss
    return minutes if _number(minutes, 0, MAX_MINUTES) else None


def _aggregate(zone, error):
    count = zone.get("samples", 0) + 1
    zone["samples"] = count
    zone["absolute_error_minutes"] = zone.get("absolute_error_minutes", 0) + abs(error)
    zone["signed_error_minutes"] = zone.get("signed_error_minutes", 0) + error


def observe(state, frame, settings, result, profiles):
    """Record first valid comfort crossing after an actual setback and recovery.

    Call after controller.evaluate with its output and the same learned profiles.
    Repeated emitters on one temperature probe contribute only one event.
    """
    data = state.setdefault("recovery_score", {"zones": {}})
    zones = data.setdefault("zones", {})
    now = frame.get("ts")
    if not _number(now, 0, 253402300799):
        return
    units = {}
    for unit in frame.get("units", ()):
        if isinstance(unit, dict) and unit.get("temperature"):
            units.setdefault(unit["temperature"], []).append(unit)
    requests = {}
    for item in result:
        request = item.get("occupancy_plan", {})
        entity = item.get("entity")
        for probe, group in units.items():
            if any(u.get("entity") == entity for u in group):
                requests.setdefault(probe, request)
                break
    for probe, request in requests.items():
        group = units[probe]
        zone = zones.setdefault(probe, {})
        pending = zone.get("pending")
        room = group[0].get("room_c")
        fresh = all(
            u.get("room_c") == room
            and _number(u.get("reported_ts"), now - 300, now)
            and u.get("available", True)
            for u in group
        ) and _number(room, 5, 40)
        target = request.get("home_min_c")
        reason = request.get("reason")
        if pending:
            if (not fresh or target != pending["target_c"] or
                    now < pending["start_ts"] or now - pending["start_ts"] > MAX_MINUTES * 60 or
                    reason in ("limited_setback", "scheduled_setback", "device_limits", "conflicting_limits")):
                zone.pop("pending", None)
            elif room >= target:
                actual = (now - pending["start_ts"]) / 60
                error = pending["forecast_minutes"] - actual
                _aggregate(zone, error)
                zone["last"] = {"forecast_minutes": pending["forecast_minutes"],
                                "actual_minutes": actual, "error_minutes": error}
                zone.pop("pending", None)
        if reason in ("limited_setback", "scheduled_setback") and fresh and room < target:
            zone["setback_seen"] = True
        if (reason == "recover_now" or request.get("mode") == "home") and zone.pop("setback_seen", False):
            if not fresh or not _number(target, 5, 40) or room >= target:
                continue
            profile = profiles.get(probe, {})
            outdoor = frame.get("outdoor_c")
            loss = profile.get("loss_per_h")
            heat = profile.get("recovery_k_h", profile.get("heat_k_h"))
            if not (_number(outdoor, -80, 60) and _number(loss, 1e-6, 2)
                    and _number(heat, 0.001, 100) and
                    _number(profile.get("confidence"), 0.5, 1)):
                continue
            forecast = _forecast(room, target, outdoor, loss, heat)
            if forecast is not None:
                zone["pending"] = {"start_ts": now, "target_c": target,
                                   "forecast_minutes": forecast}
    # Keep only probes present in this frame, including bounded completed totals.
    for probe in list(zones):
        if probe not in units:
            zones.pop(probe)


def summary(state):
    """Return minute errors; positive bias means overpredicted recovery time."""
    zones = state.get("recovery_score", {}).get("zones", {})
    details = {}
    samples = pending = 0
    absolute = signed = 0.0
    for probe, zone in zones.items():
        count = zone.get("samples", 0)
        total_abs = zone.get("absolute_error_minutes", 0)
        total_signed = zone.get("signed_error_minutes", 0)
        samples += count
        absolute += total_abs
        signed += total_signed
        pending += int("pending" in zone)
        details[probe] = {"samples": count, "mae": total_abs / count if count else None,
                          "bias": total_signed / count if count else None,
                          "pending": "pending" in zone, "last": zone.get("last")}
    return {"samples": samples, "mae": absolute / samples if samples else None,
            "bias": signed / samples if samples else None, "pending": pending,
            "persistence_mae": None, "skill_pct": None, "zones": details}
