"""Pure absence planning. All times are Unix seconds, all bands are in °C.

Compare ideal modulating thermostats using a conservative first-order room
model. A full-load hour is the energy of running this zone for one hour.
Prices weight those hours using a 1 kW reference per zone, sharing available
PV equally. Neither instantaneous whole-house watts nor thermal rates tell
us a zone's electrical input, so these scores are not savings estimates.
"""

from math import expm1, isfinite, log1p


def _valid(value, low, high):
    return type(value) in (float, int) and low <= value <= high and isfinite(value)


def _window(hours, slots, outdoor, export, count):
    """First two days and final eight hours at 15 min, at most 24 steps between."""
    fine_end = min(hours, 48 if len(slots) > 96 else 24)
    tail = max(fine_end, hours - 8)
    edges = [i / 4 for i in range(192) if i / 4 < fine_end]
    if tail > fine_end:
        edges.extend(fine_end + (tail - fine_end) * i / 24 for i in range(24))
    edges.extend(tail + i / 4 for i in range(32) if tail + i / 4 < hours)
    edges.append(hours)
    # Price gaps outside the forecast use its mean, with no assumed PV.
    prices = [s.get("price") for s in slots[:192] if _valid(s.get("price"), -100, 100)]
    fallback = sum(prices) / len(prices) if prices else 1.0
    steps = []
    for start, end in zip(edges, edges[1:]):
        index = int(start * 4)
        slot = slots[index] if index < min(len(slots), 192) else {}
        air = slot.get("outdoor_c")
        price = slot.get("price")
        solar = slot.get("solar_kw")
        if not _valid(air, -80, 60):
            air = outdoor
        if not _valid(price, -100, 100):
            price = fallback
        elif _valid(export, -100, 100) and _valid(solar, 0, 100000):
            price += min(1, solar / count) * (export - price)
        steps.append((start, end - start, air, price))
    return steps, bool(prices)


def _rollout(steps, room, target, setback, resume, loss, heat):
    """Integrate dT/dt = loss*(outside-T) + heat*duty.

    Coast to the active lower limit, then hold it. During recovery run at
    full output until reaching comfort. Include holding after early recovery.
    """
    score = energy = rebound = 0.0
    for start, duration, air, price in steps:
        limit = setback if start < resume else target
        duty = max(0, (limit - air) * loss / heat)
        if air >= limit and room >= limit:
            run = 0
            room += (air - room) * -expm1(-loss * duration)
        elif room > limit:
            coast = min(duration, log1p((room - limit) / (limit - air)) / loss)
            run = (duration - coast) * min(1, duty)
            room += (air - room) * -expm1(-loss * coast)
            if coast < duration:
                room = limit
        elif room < limit and duty < 1:
            warm = min(
                duration, log1p((limit - room) / (heat / loss + air - limit)) / loss
            )
            run = warm + (duration - warm) * duty
            if start >= resume:
                rebound += warm
            room += (air + heat / loss - room) * -expm1(-loss * warm)
            if warm < duration:
                room = limit + max(0, air - limit) * -expm1(-loss * (duration - warm))
        else:
            run = duration * min(1, duty)
            room += (air + heat / loss * min(1, duty) - room) * -expm1(-loss * duration)
        energy += run
        score += run * price
    if room < target - 1e-6:
        return None
    return dict(
        resume_h=resume,
        min_c=setback,
        full_load_h=energy,
        recovery_h=rebound,
        score=score,
    )


def recovery_inputs(profile, heat, loss, steps):
    """Use identical margins for the trip planner and recovery audit."""
    margin = (1 - profile["confidence"]) * 0.5
    heat *= 1 - margin
    loss *= 1 + margin
    # A validated extra loss can consume recovery reserve. Do not count
    # temporary warm supply as guaranteed capacity for a scheduled return.
    air = profile.get("ventilation") or {}
    rate = air.get("adjustment_k_h")
    if air.get("status") == "validated" and _valid(rate, -0.75, 0):
        # Equivalent outdoor offset for the first hour only. Use separate
        # steps so one room's ventilation cannot leak into a neighbouring zone.
        steps = [
            (start, duration, weather + (rate / loss if start < 1 else 0), price)
            for start, duration, weather, price in steps
        ]
    return heat, loss, steps


def _zone(units, profile, now, outdoor, floor, budget, hours, steps):
    low = float(max(u["min_c"] for u in units))
    high = float(min(u["max_c"] for u in units))
    if low > high:
        # No shared band exists. Leave each device on its own limits.
        return None
    band = dict(min_c=low, max_c=high, resume_ts=None, reason="home")
    if hours == 0:
        return band
    room = units[0].get("room_c")
    if (
        not _valid(room, 5, 40)
        or any(
            u.get("room_c") != room
            # Freshness is HA's judgement: learned cadence or plausible silence.
            or u.get("fresh") is False
            or not _valid(u.get("reported_ts"), 0, now)
            or u.get("mode") not in ("heat", "off")
            for u in units
        )
        or not _valid(outdoor, -80, 60)
    ):
        return dict(band, reason="unreliable_sensor")
    if low <= floor or low >= high or room < floor:
        return dict(band, reason="floor_or_limits")
    confidence = profile.get("confidence")
    heat = profile.get("recovery_k_h", profile.get("heat_k_h"))
    loss = profile.get("loss_per_h")
    if not (
        _valid(confidence, 0.5, 1)
        and _valid(profile.get("samples"), 8, 1e12)
        and _valid(heat, 0.001, 100)
        and _valid(loss, 1e-6, 2)
    ):
        return dict(band, reason="cold_start")
    # Do not let a long unvalidated rollout justify deep cooling. Check
    # published errors before each decision, never the current outcome.
    quality = profile.get("quality", {})
    hour = quality.get("60", {})
    if (
        hour.get("samples", 0) >= 12
        and hour["mae_c"] > hour["persistence_mae_c"] + 0.05
    ):
        return dict(band, reason="forecast_error")
    heat, loss, steps = recovery_inputs(profile, heat, loss, steps)
    net = heat - loss * (low - min(s[2] for s in steps))
    if net <= 0:
        return dict(band, reason="insufficient_heat")
    # With a date, schedule recovery before arrival. Without one, bound
    # spontaneous recovery by the user's budget and at most one degree.
    depth = (
        min(low - floor, net * 8)
        if hours is not None
        else min(low - floor, 1, net * budget / 60)
    )
    if quality and hours is not None:
        lead = next(
            (h for h in (15, 30, 60, 120, 240, 480, 1440) if hours * 60 <= h), 1440
        )
        error = quality.get(str(lead), {})
        if error.get("samples", 0) < 12 or error["mae_c"] >= error["persistence_mae_c"]:
            depth = min(depth, 1, net * budget / 60)
    if depth < 0.1 or (hours is None and room < low - depth):
        return dict(band, reason="recovery_limit")
    starts = [
        s[0] for s in steps if s[0] > 0 and hours is not None and hours - s[0] <= 8
    ]
    if hours is None:
        starts = [24.0]
    baseline = _rollout(steps, room, low, low, 0, loss, heat)
    if baseline is None:
        return dict(band, reason="recover_now", resume_ts=now)
    options = [baseline]
    for fraction in (0.25, 0.5, 0.75, 1):
        limit = low - depth * fraction
        candidates = [
            result
            for start in starts
            if (result := _rollout(steps, room, low, limit, start, loss, heat))
            is not None
        ]
        if candidates:
            options.append(
                min(
                    candidates,
                    key=lambda x: (x["score"], x["full_load_h"], -x["resume_h"]),
                )
            )
    best = min(options, key=lambda x: (x["score"], x["full_load_h"]))
    band.update(options=options, selected=options.index(best))
    if best is baseline:
        return dict(
            band,
            reason="recover_now" if room < low else "hold_comfort",
            resume_ts=now if hours is not None else None,
        )
    limit = best["min_c"]
    return dict(
        band,
        min_c=limit,
        max_c=min(high, limit + min(0.5, high - low, (low - limit) / 2)),
        resume_ts=now + best["resume_h"] * 3600 if hours is not None else None,
        reason="scheduled_setback" if hours is not None else "limited_setback",
    )


def plan(settings, frame, profiles, slots, export_eur_kwh=None):
    """Return one effective band per shared temperature probe, without I/O."""
    now = frame["ts"]
    mode = settings.get("mode", "home")
    until = settings.get("return_ts")
    floor = settings.get("floor_c", 18)
    budget = settings.get("max_recovery_minutes", 60)
    if (
        mode not in ("away", "vacation")
        or (mode == "vacation" and until is None)
        or (until is not None and (not _valid(until, 0, 253402300799) or until <= now))
        or not _valid(floor, 16, 24)
        or type(budget) is not int
        or not 15 <= budget <= 240
    ):
        mode = "home"
    groups = {}
    for unit in frame["units"]:
        groups.setdefault(unit["temperature"], []).append(unit)
    hours = 0 if mode == "home" else (until - now) / 3600 if until is not None else None
    outdoor = frame.get("outdoor_c")
    steps, priced = [], False
    if groups and hours != 0:
        # Undated absences compare one day plus a hypothetical recovery.
        steps, priced = _window(
            24 + budget / 60 if hours is None else hours,
            slots,
            outdoor,
            export_eur_kwh,
            len(groups),
        )
    zones = {}
    conflicts = []
    for key, group in groups.items():
        band = _zone(
            group, profiles.get(key, {}), now, outdoor, floor, budget, hours, steps
        )
        if band is None:
            conflicts.append(key)
        else:
            zones[key] = band
    return {
        "mode": mode,
        "score_basis": "tariff_1kw_reference" if priced else "full_load_hours",
        "zones": zones,
        "conflicting_limits": conflicts,
    }
