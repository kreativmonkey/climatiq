"""Freeze a recovery estimate at the end of a real setback, then time it."""

from math import isfinite

from . import occupancy

MAX_MINUTES = 480
MAX_GAP = 900
MAX_EVENTS = 32


def _number(value, low, high):
    return type(value) in (int, float) and isfinite(value) and low <= value <= high


def _forecast(room, target, outdoor, profile, slots):
    """Use the planner's full-output model and conservative recovery margins."""
    confidence = profile.get("confidence")
    heat = profile.get("recovery_k_h", profile.get("heat_k_h"))
    loss = profile.get("loss_per_h")
    if not (
        _number(outdoor, -80, 60)
        and _number(confidence, 0.5, 1)
        and _number(heat, 0.001, 100)
        and _number(loss, 1e-6, 2)
    ):
        return None
    steps, _ = occupancy._window(MAX_MINUTES / 60, slots, outdoor, None, 1)
    heat, loss, steps = occupancy.recovery_inputs(profile, heat, loss, steps)
    estimate = occupancy._rollout(steps, room, target, target, 0, loss, heat)
    if estimate and 0 < estimate["recovery_h"] <= MAX_MINUTES / 60:
        return estimate["recovery_h"] * 60
    return None


def interrupt(state):
    """Keep completed observations but never bridge a restart or sensor gap."""
    for zone in state.values():
        zone.pop("pending", None)
        zone.pop("setback", None)


def _observe_zone(zone, now, group, plans, forecast):
    room = group[0].get("room_c")
    reported = group[0].get("reported_ts")
    fresh = (
        _number(room, 5, 40)
        and _number(reported, now - MAX_GAP, now)
        and all(
            u.get("room_c") == room and u.get("mode") in ("heat", "off") for u in group
        )
    )
    reason = plans[0]["reason"]
    target = max(p["home_min_c"] for p in plans)
    pending = zone.get("pending")
    setback = zone.get("setback")
    last = zone.get("last_ts", now)
    zone["last_ts"] = now
    if (
        not fresh
        or not 0 <= now - last <= MAX_GAP
        or any(p["reason"] != reason for p in plans)
    ):
        zone.pop("pending", None)
        zone.pop("setback", None)
        return
    if reason in ("limited_setback", "scheduled_setback"):
        zone.pop("pending", None)
        zone["setback"] = target
        return
    zone.pop("setback", None)
    if reason not in ("recover_now", "home"):
        zone.pop("pending", None)
        return
    if pending:
        if (
            target != pending["target_c"]
            or now - pending["start_ts"] > MAX_MINUTES * 60
        ):
            zone.pop("pending", None)
        elif room >= target and reported > pending["start_ts"]:
            actual = (reported - pending["start_ts"]) / 60
            events = zone.setdefault("events", [])
            events.append(
                dict(
                    forecast_minutes=pending["forecast_minutes"],
                    actual_minutes=actual,
                    error_minutes=pending["forecast_minutes"] - actual,
                )
            )
            del events[:-MAX_EVENTS]
            zone.pop("pending", None)
        return
    # The start reading must be fresh by the sensor's learned cadence (HA's
    # flag); without the flag keep the bootstrap bound of 300 s.
    fresh_start = group[0].get("fresh")
    if fresh_start is None:
        fresh_start = now - reported <= 300
    if setback == target and room < target and fresh_start:
        minutes = forecast(room, target)
        if minutes is not None:
            zone["pending"] = dict(
                start_ts=now, target_c=target, forecast_minutes=minutes
            )


def observe(state, frame, result, slots=()):
    """Time the first fresh crossing of the shared home minimum per probe."""
    groups = {}
    for unit, info in zip(frame["units"], result, strict=True):
        groups.setdefault(unit["temperature"], []).append((unit, info))
    for key in state.keys() - groups.keys():
        del state[key]
    for key, pairs in groups.items():
        units, infos = zip(*pairs, strict=True)
        zone = state.setdefault(key, {})
        profile = infos[0]["building_model"]
        _observe_zone(
            zone,
            frame["ts"],
            units,
            [i["occupancy_plan"] for i in infos],
            lambda room, target: _forecast(
                room, target, frame.get("outdoor_c"), profile, slots
            ),
        )


def _metrics(events):
    n = len(events)
    errors = [e["error_minutes"] for e in events]
    return dict(
        samples=n,
        mae=sum(map(abs, errors)) / n if n else None,
        bias=sum(errors) / n if n else None,
    )


def summary(state):
    """Positive bias means the forecast allowed more time than was needed."""
    zones = {}
    events = []
    for probe, zone in state.items():
        rows = zone.get("events", [])
        events.extend(rows)
        zones[probe] = {
            **_metrics(rows),
            "pending": zone.get("pending"),
            "last": rows[-1] if rows else None,
        }
    return {
        **_metrics(events),
        "zones": zones,
        "pending": sum("pending" in z for z in state.values()),
        "persistence_mae": None,
        "skill_pct": None,
    }
