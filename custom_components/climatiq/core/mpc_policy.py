"""Receding-horizon heat control for one multi-split, with no HA or device I/O.

Search eight 15-minute moves and 22 hourly moves. Only the first move is proposed to the caller.
Future moves use the same device options plus returns to the measured settings.
Each branch forecasts the whole outdoor unit, so neither its power nor the
available PV is allocated independently to every indoor unit.
"""

from dataclasses import dataclass
from math import isfinite
from statistics import mean, median
from time import monotonic

from . import response_score

HORIZON = 8
DAY = 96
COARSE_WIDTH = 2
# Both budgets apply only to the optional hourly extension.
MAX_EVALUATIONS = 1800
BUDGET_SECONDS = 0.85
STEP_HOURS = 0.25
NOMINAL_EUR_KWH = 0.30
# Bound work in the HA executor even with many rooms and admissible actions.
BEAM_WIDTH = 5
MAX_CHANGES = 16


@dataclass
class _Path:
    frame: dict
    cold_slots: tuple = ()
    steps: tuple = ()
    power: tuple = ()
    rooms: tuple = ()
    confidence: float = 1.0
    score: float = 0.0


def _number(value, low, high):
    return type(value) in (float, int) and low <= value <= high


def _valid_change(unit, change):
    if not isinstance(change, dict) or len(change) != 1:
        return False
    if "mode" in change:
        return change["mode"] in ("off", "heat")
    if unit["mode"] != "heat":
        return False
    if "quiet" in change:
        return type(unit.get("quiet")) is bool and type(change["quiet"]) is bool
    if "fan" in change:
        return unit["fan"] > 0 and _number(change["fan"], 1, 100)
    if "setpoint_c" in change:
        return _number(change["setpoint_c"], 16, 30) and (
            abs(change["setpoint_c"] - unit["setpoint_c"]) in (0.5, 1)
            or _response_target(unit, change["setpoint_c"])
        )
    return False


def _response_target(unit, setpoint):
    """A learned device response target the adapter offered for this unit."""
    targets = unit.get("response_targets")
    return isinstance(targets, dict) and setpoint in targets.values()


def _direction(key, target, unit):
    if key == "quiet":
        return -1 if target else 1
    if key == "mode":
        return 1 if target == "heat" else -1
    return 1 if target > unit[key] else -1


def _coarse_options(unit, original):
    """Keep the device grid, even several moves away from the measured setting."""
    step = original.get("step_c")
    if step in (0.5, 1):
        for target in (unit["setpoint_c"] - step, unit["setpoint_c"] + step):
            if (
                original.get("device_min_c", 16)
                <= target
                <= original.get("device_max_c", 30)
            ):
                yield {"setpoint_c": target}
    elif unit["setpoint_c"] != original["setpoint_c"]:
        yield {"setpoint_c": original["setpoint_c"]}
    for change in original["options"]:
        if ("fan" in change and not unit.get("quiet")) or (
            not step and "setpoint_c" in change
        ):
            yield change
    if not unit.get("quiet") and unit["fan"] != original["fan"]:
        yield {"fan": original["fan"]}
    # Later in the beam only upward targets: can_lower and the room the
    # targets were computed for apply to the measured state alone.
    for target in (original.get("response_targets") or {}).values():
        if target > unit["setpoint_c"]:
            yield {"setpoint_c": target}


def _moves(path, initial, coarse=False):
    """Offer one change per slot, with a 30-minute mode dwell in the rollout."""
    yield None, {}
    units = path.frame["units"]

    # Prefer rooms already outside their band if the branch limit is reached.
    def urgency(i):
        u = units[i]
        return max(u["min_c"] - u["room_c"], u["room_c"] - u["max_c"], 0)

    count = 0
    for i in sorted(range(len(units)), key=urgency, reverse=True):
        u, original = units[i], initial[i]
        # A fan trial owns this unit: hold every setting until it hands back.
        if original.get("locked"):
            continue
        if coarse:
            options = _coarse_options(u, original)
        else:
            options = list(original["options"])
            for key in ("fan", "setpoint_c", "mode"):
                if u[key] != original[key]:
                    options.append({key: original[key]})
        for change in options:
            if not _valid_change(u, change):
                continue
            key, target = next(iter(change.items()))
            # Never jump straight between opposite options via a double step.
            # Learned response targets are absolute settings, valid from anywhere.
            if target == u[key] or (
                not (
                    coarse
                    and key == "setpoint_c"
                    and original.get("step_c") in (0.5, 1)
                )
                and not (key == "setpoint_c" and _response_target(u, target))
                and original[key] not in (target, u[key])
            ):
                continue
            if (
                key == "mode"
                and path.steps
                and path.steps[-1][0] == i
                and "mode" in path.steps[-1][1]
            ):
                continue
            direction = _direction(key, target, u)
            if (direction < 0 and u["room_c"] < u["min_c"]) or (
                direction > 0 and u["room_c"] > u["max_c"]
            ):
                continue
            yield i, change
            count += 1
            if count >= MAX_CHANGES:
                return


def comfort_target(unit, preference):
    low, high = unit["min_c"], unit["max_c"]
    for key in ("suggested_target_c", "baseline_target_c"):
        value = preference.get(key)
        if type(value) in (float, int) and isfinite(value):
            return min(high, max(low, value))
    return (low + high) / 2


def target_at(unit, ts):
    """The unit's target at a time, following known changes during the day."""
    target = unit.get("target_c", (unit["min_c"] + unit["max_c"]) / 2)
    for start, value in unit.get("target_path") or ():
        if start > ts:
            break
        target = value
    return target


def _comfort(unit, temp, confidence, preceding, target):
    """Asymmetric discomfort, with a reserve for uncertain forecasts near the band."""
    # The reserve is capped for narrow comfort bands. Penalize the cold side
    # more heavily, especially when a deficit persists over several slots.
    reserve = min(0.15 * (1 - confidence), (unit["max_c"] - unit["min_c"]) / 4)
    cold = max(0.0, unit["min_c"] + reserve - temp)
    hot = max(0.0, temp - unit["max_c"] + reserve)
    # 3.2 per K²-hour makes a steady 0.25 K deficit cost 0.20 per hour,
    # more than saving 0.5 kW at €0.30/kWh (0.15). Below the band only
    # the existing, steeper cold term grows further.
    deficit = max(0, target - max(temp, unit["min_c"]))
    return (
        3.2 * deficit**2
        + (8 * cold + 4 * cold**2) * min(2, 1 + 0.25 * preceding)
        + 4 * hot
        + 2 * hot**2
    )


def effective_price(slot, export, watts):
    """Value the solar share at the forgone export price."""
    if not watts or not _number(export, -100, 100):
        return slot["price"]
    share = min(1, slot["solar_kw"] * 1000 / watts)
    return (1 - share) * slot["price"] + share * export


def _advance(path, move, predict, state, slot, export, terminal, secondary=0):
    frame = path.frame
    index, change = move
    actions = list(frame["units"])
    if index is not None:
        actions[index] = {**actions[index], **change}
    weather = slot.get("outdoor_c")
    if _number(weather, -60, 60):
        frame = {**frame, "outdoor_c": weather}
    result = predict(state, frame, actions)
    if not result:
        return None
    rooms, watts, confidence = (
        result["rooms_c"],
        result["power_w"],
        result["confidence"],
    )
    if (
        len(rooms) != len(actions)
        or not _number(watts, 0, 50000)
        or not _number(confidence, 0, 1)
        or any(
            not _number(t, -20, 60) or abs(t - u["room_c"]) > 3
            for t, u in zip(rooms, actions, strict=True)
        )
    ):
        return None

    if len(path.steps) >= HORIZON:
        confidence *= 0.96 ** (1 + (len(path.steps) - HORIZON) // 4)
    # Charge all solar consumption at the forgone export tariff. In the
    # objective, never reward wasting electricity at negative prices.
    rate = effective_price(slot, export, watts)
    energy = watts / 1000 * STEP_HOURS
    cost = rate * energy
    # Limit the combined price leverage to €1 per kWh for ranking only.
    score = path.score + min(energy, max(0, cost) + secondary * energy)
    if change:
        # Keep a reversible quiet fan reduction cheaper than a temperature
        # change. Mode transitions also incur a compressor cycling penalty.
        score += (
            0.05
            if "mode" in change
            else 0.005
            if "fan" in change or "quiet" in change
            else 0.015
        )
        score += 0.008 * (1 - confidence)

    units = []
    cold_slots = []
    for i, (u, t) in enumerate(zip(actions, rooms, strict=True)):
        # A long-range recovery can begin inside the rollout.
        band = u.get("return_band")
        if band and frame["ts"] + 900 >= band["resume_ts"]:
            low, high = band["home_min_c"], band["home_max_c"]
            u = {
                **u,
                "min_c": low,
                "max_c": high,
                "target_c": band.get("home_target_c", (low + high) / 2),
                "target_path": None,
                "return_band": None,
            }
        elif u.get("target_path"):
            u = {**u, "target_c": target_at(u, frame["ts"] + 900)}
        delta = t - u["room_c"]
        target = u.get("target_c", (u["min_c"] + u["max_c"]) / 2)
        target = max(u["min_c"], min(target, u["max_c"]))
        # A cheaper rise above target buys up to half a degree of flexibility
        # in a later expensive slot, independently for each room and path.
        preheat = u.get("preheat_price")
        if (
            not slot.get("flat")
            and preheat is not None
            and rate > preheat + 1e-6
            and t >= max(u["min_c"], target - 0.5)
        ):
            target -= 0.5
        elif (
            i == index
            and change.get("setpoint_c", 0) > frame["units"][i]["setpoint_c"]
            and delta > 0
            and t > target
        ):
            u = {**u, "preheat_price": rate}
        preceding = path.cold_slots[i] if path.cold_slots else 0
        cold_slots.append(preceding + 1 if t < u["min_c"] else 0)
        score += (STEP_HOURS + (0.5 if terminal else 0)) * _comfort(
            u, t, confidence, preceding, target
        )
        score += 0.04 * abs(delta)
        if u["mode"] == "heat" and not u.get("quiet"):
            score += STEP_HOURS * 0.18 * (u["fan"] / 100) ** 2
        # Quarters since this unit's fan level changed, for effects measured
        # over a limited duration. Unknown unless the plan or caller set it.
        if i == index and "fan" in change:
            quarters = 1
        elif u.get("fan_quarters") is not None:
            quarters = u["fan_quarters"] + 1
        else:
            quarters = None
        # No forecast of the next ventilation stage. Use the measured impulse once.
        units.append(
            {**u, "room_c": t, "trend": delta, "air_k_h": 0, "fan_quarters": quarters}
        )

    return _Path(
        cold_slots=tuple(cold_slots),
        frame={
            **frame,
            "ts": frame["ts"] + 900,
            "units": units,
            "power_w": watts,
            "power_fresh": True,
        },
        steps=(*path.steps, move),
        power=(*path.power, watts),
        rooms=(*path.rooms, list(rooms)),
        confidence=min(confidence, path.confidence)
        if len(path.steps) < HORIZON
        else path.confidence,
        score=score,
    )


def _immediate_comfort(candidate, baseline, initial):
    """Value immediate relief separately from sustained heat and fan noise."""
    index, change = candidate.steps[0]
    unit = initial[index]
    temp = unit["room_c"]
    predicted = candidate.rooms[0][index]
    target = unit.get("target_c", (unit["min_c"] + unit["max_c"]) / 2)
    # A typical half-degree step moves the room about 0.15 K per quarter.
    # Leave 0.25 K of hysteresis and treat drift below 0.01 K as stationary.
    # Offset one change and the small movement cost only for useful cooling.
    if (
        change.get("setpoint_c", unit["setpoint_c"]) < unit["setpoint_c"]
        and target + 0.25 < temp <= unit["max_c"]
        and unit["trend"] >= -0.01
        and baseline.rooms[0][index] >= temp - 0.01
        and target <= predicted < temp
        and predicted < baseline.rooms[0][index]
    ):
        return 0.035
    # At the transition to holding, prefer the quieter step first. Require
    # headroom for another 30 minutes at the predicted cooling rate, and
    # don't delay a more effective correction of imminent overheating.
    if (
        (change.get("quiet") is True or change.get("fan", unit["fan"]) < unit["fan"])
        and unit["min_c"] <= temp <= unit["max_c"] + 0.3
        and predicted <= unit["max_c"]
        and all(u["room_c"] >= u["min_c"] or not u["options"] for u in initial)
        and predicted + 2 * min(0, predicted - temp) >= unit["min_c"] + 0.1
    ):
        return 0.12
    if (
        temp < unit["min_c"]
        and unit["trend"] <= 0
        and predicted >= baseline.rooms[0][index]
        and baseline.rooms[0][index] < unit["min_c"]
    ):
        # _moves already rules out heat reductions below the lower limit.
        # The credit is bounded and disappears as evidence accumulates.
        return 0.1 * (1 - candidate.confidence)
    return 0


def _fine_beam(state, frame, window, predictor, export, penalty):
    """Complete all eight quarters and retain hold alongside the final beam."""
    initial = frame["units"]
    evaluations = 0
    baseline = _Path(frame)
    paths = [baseline]
    for step, slot in enumerate(window[:HORIZON]):
        candidates = []
        unchanged = None
        for path in paths:
            for move in _moves(path, initial):
                evaluations += 1
                candidate = _advance(
                    path,
                    move,
                    predictor,
                    state,
                    slot,
                    export,
                    step == HORIZON - 1,
                    penalty,
                )
                if candidate is not None and isfinite(candidate.score):
                    if path is baseline and move[0] is None:
                        unchanged = candidate
                    elif not step and unchanged:
                        candidate.score -= _immediate_comfort(
                            candidate, unchanged, initial
                        )
                    candidates.append(candidate)
        if not candidates:
            raise ValueError("no physically plausible forecast")
        paths = sorted(candidates, key=lambda p: p.score)[:BEAM_WIDTH]
        # Never discard the no-intervention reference on the strength of a
        # short-lived advantage. A change can have a delayed thermal cost.
        if step < HORIZON - 1 and unchanged and all(p is not unchanged for p in paths):
            paths[-1] = unchanged
        baseline = unchanged

    if baseline and all(path is not baseline for path in paths):
        paths.append(baseline)
    return paths, evaluations


def plan(
    state, frame, slots, export_eur_kwh, *, predictor=None, hours=24, responses=None
):
    """Return one admissible move and its joint forecast. Replan on new evidence.

    Prices are EUR/kWh. With incomplete prices use the median known price for
    ranking uncovered slots, or the nominal price when none are known. In both cases
    report only the longest fully priced tier. Unsupported model branches are discarded.
    """
    if predictor is None:
        from .mpc_learning import predict as predictor

    initial = frame["units"]
    if (
        not initial
        or len({u["entity"] for u in initial}) != len(initial)
        or not _number(frame["ts"], 0, 1e11)
        or not _number(frame["power_w"], 0, 50000)
        or not _number(frame["outdoor_c"], -60, 60)
        or any(
            u["mode"] not in ("heat", "off")
            or not _number(u["room_c"], -20, 60)
            or not _number(u["trend"], -3, 3)
            or not _number(u["fan"], 0, 100)
            or not _number(u["setpoint_c"], 16, 30)
            or not 16 <= u["min_c"] < u["max_c"] <= 28
            for u in initial
        )
    ):
        raise ValueError("invalid multi-split state")
    if hours not in (2, 24):
        raise ValueError("expected a 2 or 24 hour horizon")
    horizon = hours * 4
    # The HA adapter already flattens variable tariffs when shifting is off.
    # Enforce the same contract for direct callers supplying raw flat slots.
    day = slots[:DAY]
    if any(
        not _number(s["price"], -100, 100) or not _number(s["solar_kw"], 0, 100000)
        for s in day
    ):
        raise ValueError("invalid economic forecast")
    if (
        day
        and all(s.get("flat") for s in day)
        and any(s["price"] != day[0]["price"] or s["solar_kw"] for s in day)
    ):
        rate = mean(s["price"] for s in day)
        window = [
            {**s, "price": rate, "solar_kw": 0, "ranking_only": True}
            for s in day[:horizon]
        ]
    else:
        window = list(day[:horizon])
    fallback = median(s["price"] for s in window) if window else NOMINAL_EUR_KWH

    def energy_penalty(priced):
        if not priced:
            return 0
        if not priced[0].get("flat"):
            return max(0.01, 0.1 * mean(abs(s["price"]) for s in priced))
        return NOMINAL_EUR_KWH if median(s["price"] for s in priced) <= 0 else 0

    fine_secondary = energy_penalty(window[:HORIZON])
    secondary = energy_penalty(window)
    window.extend(
        [{"price": fallback, "solar_kw": 0, "flat": True, "ranking_only": True}]
        * (horizon - len(window))
    )
    export = export_eur_kwh if _number(export_eur_kwh, -100, 100) else None

    missing_weather = [not _number(s.get("outdoor_c"), -60, 60) for s in window]
    anticipate = (
        not all(missing_weather)
        or any(not s.get("flat") for s in window)
        or any(u.get("return_band") for u in initial)
    )
    for i, missing in enumerate(missing_weather):
        if missing:
            window[i] = {**window[i], "outdoor_c": frame["outdoor_c"]}
    # Keep a complete two-hour winner for fallback. The day objective must
    # value consumption consistently from the first quarter, before pruning.
    paths, evaluations = _fine_beam(
        state, frame, window, predictor, export, fine_secondary
    )
    best = paths[0]
    accuracy = response_score.day_accuracy(responses or {}, frame["ts"])
    day_reason = accuracy.pop("day_horizon_reason")
    if day_reason != "validated":
        # Extend the actual short plan so the published settings and the
        # 30-minute emergency check agree with the command we can execute.
        paths = [best]
    elif secondary != fine_secondary:
        paths, calls = _fine_beam(state, frame, window, predictor, export, secondary)
        evaluations += calls
    fine_evaluations = evaluations
    deadline = monotonic() + BUDGET_SECONDS if horizon > HORIZON else None
    fallback_reason = None

    def rank(path):
        # Without forecast evidence, keep the immediate correction or fan
        # preference from the short plan when a viable continuation exists.
        return (not anticipate and path.steps[0] != best.steps[0], path.score)

    # Keep the entire fine winner intact until every hour succeeds.
    for start in range(HORIZON, horizon, 4):
        weight = 0.9 ** (1 + (start - HORIZON) // 4)
        for offset in range(4):
            candidates = []
            for path in paths:
                moves = (
                    _moves(path, initial, coarse=True) if not offset else [(None, {})]
                )
                for move in moves:
                    if (
                        evaluations - fine_evaluations >= MAX_EVALUATIONS
                        or monotonic() >= deadline
                    ):
                        fallback_reason = "budget"
                        break
                    evaluations += 1
                    candidate = _advance(
                        path,
                        move,
                        predictor,
                        state,
                        window[start + offset],
                        export,
                        start + offset == horizon - 1,
                        secondary,
                    )
                    if candidate and isfinite(candidate.score):
                        candidate.score = path.score + weight * (
                            candidate.score - path.score
                        )
                        candidates.append(candidate)
                if fallback_reason:
                    break
            if fallback_reason or not candidates or monotonic() >= deadline:
                fallback_reason = fallback_reason or (
                    "budget" if candidates else "unsupported"
                )
                break
            # Screen all rooms after one quarter. Hold the best four
            # alternatives for the remaining three quarters of this hour.
            width = COARSE_WIDTH if offset == 3 else 4
            paths = []
            seen = set()
            for candidate in sorted(candidates, key=rank):
                settings = tuple(
                    (
                        u["mode"],
                        u["setpoint_c"],
                        u["fan"],
                        u.get("quiet"),
                        u["room_c"],
                        u["trend"],
                        u.get("preheat_price"),
                    )
                    for u in candidate.frame["units"]
                )
                if settings in seen:
                    continue
                seen.add(settings)
                paths.append(candidate)
                if len(paths) == width:
                    break
        if fallback_reason:
            break
    else:
        best = paths[0]
    count = len(best.power)
    if count == HORIZON:
        day_reason = fallback_reason or "short_plan"
    # Price the winning prefix, which can differ from the standalone fine winner.
    priced = next((i for i in range(count) if window[i].get("ranking_only")), count)
    cost_slots = count if priced == count else HORIZON if priced >= HORIZON else 0
    cost = sum(
        effective_price(window[i], export, best.power[i])
        * best.power[i]
        * STEP_HOURS
        / 1000
        for i in range(cost_slots)
    )
    moves = best.steps[:HORIZON] + best.steps[HORIZON::4]
    endpoints = best.rooms[:HORIZON] + best.rooms[HORIZON + 3 :: 4]
    index, change = best.steps[0]
    reason = "hold"
    if change:
        key, target = next(iter(change.items()))
        increasing = _direction(key, target, initial[index]) > 0
        reason = (
            "more_heat"
            if increasing
            else "quieter"
            if key in ("fan", "quiet")
            else "less_heat"
        )
    return {
        "index": index,
        "change": change,
        "reason": reason,
        "steps": [{"index": i, "change": c} for i, c in moves],
        "power_w": list(best.power),
        "rooms_c": list(endpoints),
        "evaluations": evaluations,
        "weather_fallback": any(missing_weather[:count]),
        "horizon_hours": count // 4,
        **accuracy,
        "day_horizon": "control" if day_reason == "validated" else "forecast_only",
        "day_horizon_reason": day_reason,
        **({"horizon_fallback": fallback_reason} if fallback_reason else {}),
        "energy_kwh": sum(best.power) * STEP_HOURS / 1000,
        "cost_eur": cost if cost_slots else None,
        "cost_horizon_h": cost_slots // 4 if cost_slots else None,
        "confidence": best.confidence * (0.8 if any(missing_weather[:HORIZON]) else 1),
    }
