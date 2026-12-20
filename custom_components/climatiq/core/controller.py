"""Connect measurements, the building model and the return-time planner.

An installation owns a state dictionary. Only real reports reach observe().
The output describes comfort bands, never commands or device permissions.
"""

from math import ceil, isfinite

from . import building, occupancy


def _valid(value, low, high):
    return type(value) in (float, int) and low <= value <= high and isfinite(value)


SETBACK = ("limited_setback", "scheduled_setback")


def _prepare_band(zone, units, floor):
    """Check all devices on the probe before publishing a single band."""
    low, high = zone["min_c"], zone["max_c"]
    if not _valid(low, floor, min(u["min_c"] for u in units)):
        return None
    available = [u for u in units if u.get("available", True)]
    if not available or any(u["mode"] == "heat" and u not in available for u in units):
        return None
    active = [u for u in available if u["mode"] == "heat"]
    steps = []
    for u in active or available:
        step = u.get("step_c")
        if "step_c" not in u:
            steps.append(1)
            continue
        base = u.get("device_min_c")
        cap = u.get("device_max_c")
        if step not in (0.5, 1) or base is None or cap is None:
            return None
        # The relay rounds the midpoint up. Give it a reachable safe target.
        high = max(high, base + ceil((low + high - 2 * base) / (2 * step)) * step)
        if high > cap or low < base:
            return None
        steps.append(max(1, ceil((u["min_c"] - low) / step)) + int(u["mode"] == "off"))
    if not low < high <= min(u["min_c"] for u in units):
        return None
    for u in active or available:
        if "step_c" in u:
            base, step = u["device_min_c"], u["step_c"]
            target = base + ceil((low + high - 2 * base) / (2 * step)) * step
            if target > min(high, u["device_max_c"]):
                return None
    zone["max_c"] = high
    return sum(steps) if active else max(steps)


def evaluate(state, frame, settings, slots=(), export_eur_kwh=None):
    """Update a building and return one request per emitter, in input order."""
    building.observe(state, frame)
    profiles = building.profiles(state, frame)
    plan = occupancy.plan(settings, frame, profiles, list(slots), export_eur_kwh)
    mode = plan["mode"]
    # Keep a rolling replan from postponing a promised warm-up indefinitely.
    # Reservations are tied to the exact return, never to an old trip.
    until = settings.get("return_ts")
    if mode == "home" or until is None:
        state.pop("recovery", None)
    elif state.get("recovery", {}).get("until") != until:
        state["recovery"] = {"until": until, "starts": {}}
    starts = state.get("recovery", {}).get("starts", {})
    queue = 0
    for key, zone in plan["zones"].items():
        if zone["reason"] not in SETBACK:
            continue
        group = [u for u in frame["units"] if u["temperature"] == key]
        count = _prepare_band(zone, group, settings.get("floor_c", 18))
        if count is None:
            plan["zones"][key] = {"reason": "device_limits", "resume_ts": None}
        else:
            queue += count
    for key, zone in plan["zones"].items():
        # The relay serializes the whole plant, not just each room.
        if zone["reason"] == "limited_setback" and queue * 15 > settings.get(
            "max_recovery_minutes", 60
        ):
            plan["zones"][key] = {"reason": "recovery_limit", "resume_ts": None}
        if mode == "home" or until is None:
            continue
        if zone["reason"] == "scheduled_setback":
            proposed = zone["resume_ts"] - 900 * queue
            starts[key] = min(starts.get(key, proposed), proposed)
            zone["resume_ts"] = starts[key]
        if zone["reason"] == "recover_now":
            starts[key] = frame["ts"]
        if key in starts and frame["ts"] >= starts[key]:
            plan["zones"][key] = {"reason": "recover_now", "resume_ts": starts[key]}
    result = []
    for unit in frame["units"]:
        key = unit["temperature"]
        low, high = unit["min_c"], unit["max_c"]
        zone = plan["zones"].get(key, {})
        request = {
            "mode": mode,
            "score_basis": plan["score_basis"],
            "home_min_c": low,
            "home_max_c": high,
            "return_ts": settings.get("return_ts") if mode != "home" else None,
            "min_c": low,
            "max_c": high,
            "reason": zone.get("reason", mode),
            "resume_ts": zone.get("resume_ts"),
        }
        if zone.get("reason") in SETBACK:
            request.update(zone)
        elif not zone:
            request["reason"] = "conflicting_limits"
        result.append(
            {
                "entity": unit["entity"],
                "building_model": profiles.get(key, {}),
                "occupancy_plan": request,
            }
        )
    return result
