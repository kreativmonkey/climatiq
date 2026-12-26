"""MPC-scheduled fan trials and the learned effect of each fan level, with no I/O.

A trial holds one unit's setpoint, observes 15 minutes at its current fan
level, then raises the fan one level for 30 minutes and hands it back. The
effect on the room is the probe's endpoint against a frozen counterfactual:
the joint model's rollout at the old level from the probe start, supplied by
the caller. The power effect compares the measured probe and baseline means,
valid only while no other unit changed. Results accumulate per level pair and
outdoor bin. A pair counts as proven after MIN_RESULTS results in a bin;
until then the planner only sees the base model (neutral).

State: ``{entity: device}``, JSON-serialisable.
"""

from math import floor, isfinite

SCHEMA = 1
# Design choices, not device properties:
BASELINE_S = 900  # observe the old level for one quarter first
PROBE_S = 1800  # then two quarters one level up
TRIAL_S = BASELINE_S + PROBE_S
CONFIRM_S = 300  # a fan change must echo within five minutes
MIN_RESULTS = 3  # valid results per level pair and outdoor bin
BAND_MARGIN_K = 0.2  # start only well inside the comfort band
FLAT_K = 0.05  # |trend| in K per quarter counts as roughly flat
SPACING_S = 3 * 3600  # at most one trial start per three hours
DAILY = 4  # and four per day
OUTDOOR_BIN_K = 5  # weather bins, as for the legacy fan trials
POWER_MIN_SAMPLES = 5  # meter readings per compared phase
POWER_MAX_ERROR_SHARE = 0.1  # standard error of the difference vs. baseline power
MAX_COUNT = 10**6
# Fan feedback: judged probe ticks needed, and the share needed for "not delivered".
MIN_JUDGED = 5
NOT_DELIVERED_SHARE = 2 / 3


def _number(x, lo, hi):
    return type(x) in (float, int) and isfinite(x) and lo <= x <= hi


def _new(source):
    return {
        "schema": SCHEMA,
        "source": source,
        "starts": [],
        "trial": None,
        "results": {},
        "last": None,
    }


def _valid_record(record):
    return (
        isinstance(record, list)
        and len(record) == 4
        and type(record[0]) is int
        and 0 < record[0] <= MAX_COUNT
        and _number(record[1], -5, 5)
        and type(record[2]) is int
        and 0 <= record[2] <= record[0]
        and _number(record[3], -20000, 20000)
    )


def _valid_device(dev):
    if not isinstance(dev, dict) or dev.get("schema") != SCHEMA:
        return False
    source, starts, trial = dev.get("source"), dev.get("starts"), dev.get("trial")
    results, last = dev.get("results"), dev.get("last")
    return (
        (source is None or (isinstance(source, str) and len(source) <= 256))
        and isinstance(starts, list)
        and len(starts) <= 64
        and all(_number(t, 0, 1e11) for t in starts)
        and (
            trial is None
            or (
                isinstance(trial, dict)
                and (
                    "delivery" not in trial
                    or (
                        isinstance(trial["delivery"], list)
                        and len(trial["delivery"]) == 2
                        and all(
                            type(v) is int and 0 <= v <= MAX_COUNT
                            for v in trial["delivery"]
                        )
                    )
                )
            )
        )
        and (last is None or isinstance(last, dict))
        and isinstance(results, dict)
        and len(results) <= 64
        and all(
            isinstance(pair, str)
            and len(pair) <= 16
            and isinstance(bins, dict)
            and len(bins) <= 32
            and all(
                isinstance(b, str) and len(b) <= 4 and _valid_record(r)
                for b, r in bins.items()
            )
            for pair, bins in results.items()
        )
    )


def valid_state(state):
    return isinstance(state, dict) and all(
        isinstance(k, str) and _valid_device(v) for k, v in state.items()
    )


def restore(state):
    """Keep each valid device record from a stored state, drop the rest."""
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(k, str) and _valid_device(v)}


def _device(state, entity):
    dev = state.get(entity) if isinstance(state, dict) else None
    return dev if _valid_device(dev) else None


def _bin(outdoor):
    return str(floor(outdoor / OUTDOOR_BIN_K))


def _pair(low, high):
    return f"{low:g}>{high:g}"


def locked(state, entity):
    """True while a trial owns this unit's settings."""
    dev = _device(state, entity)
    return bool(dev and dev["trial"])


def due(state, entity, unit, *, upper, outdoor, now_ts, window, quiet):
    """Whether a trial for ``unit`` one level up (``upper``) should start now.

    ``window``: the whole trial fits into the configured fan hours.
    ``quiet``: noise or recent comfort feedback blocks a raise.
    """
    dev = _device(state, entity)
    if dev and dev["trial"]:
        return {"due": False, "reason": "trial_active"}
    if unit["mode"] != "heat":
        reason = "not_heating"
    elif not upper or not unit["fan"] or upper <= unit["fan"]:
        reason = "no_level"
    elif not _number(outdoor, -60, 60):
        reason = "no_outdoor"
    elif dev and (
        (dev["results"].get(_pair(unit["fan"], upper), {}).get(_bin(outdoor)) or [0])[0]
        >= MIN_RESULTS
    ):
        reason = "proven"
    elif not window:
        reason = "fan_hours"
    elif quiet:
        reason = "quiet_feedback"
    elif not (
        unit["min_c"] + BAND_MARGIN_K <= unit["room_c"] <= unit["max_c"] - BAND_MARGIN_K
    ):
        reason = "outside_band"
    elif abs(unit["trend"]) > FLAT_K:
        reason = "not_flat"
    else:
        reason = None
    if reason:
        return {"due": False, "reason": reason}
    if dev:
        recent = [t for t in dev["starts"] if 0 <= now_ts - t < 86400]
        if recent and now_ts - max(recent) < SPACING_S:
            return {"due": False, "reason": "spacing"}
        if len(recent) >= DAILY:
            return {"due": False, "reason": "daily_limit"}
    return {"due": True, "from": unit["fan"], "to": upper}


def start(state, entity, unit, *, to, outdoor, now_ts, others):
    """Begin the baseline. ``others``: settings of every other unit, compared later."""
    dev = _device(state, entity)
    if dev is None or dev["source"] != unit.get("temperature"):
        dev = state[entity] = _new(unit.get("temperature"))
    dev["starts"] = [t for t in dev["starts"] if 0 <= now_ts - t < 86400][-16:]
    dev["starts"].append(now_ts)
    dev["trial"] = {
        "phase": "baseline",
        "from": unit["fan"],
        "to": to,
        "bin": _bin(outdoor),
        "setpoint_c": unit["setpoint_c"],
        "start": now_ts,
        "others": [list(o) for o in others],
        "power_valid": True,
        "baseline_w": [0.0, 0.0, 0],
        "probe_w": [0.0, 0.0, 0],
    }


def _finish(dev, outcome, reason, now_ts, **extra):
    trial = dev["trial"]
    dev["last"] = {
        "outcome": outcome,
        "reason": reason,
        "at": now_ts,
        "from": trial["from"],
        "to": trial["to"],
        **extra,
    }


def abort(state, entity, reason, now_ts):
    """End a trial without a result. A raised fan stays owned until it is back."""
    dev = _device(state, entity)
    if not dev or not dev["trial"]:
        return None
    raised = dev["trial"]["phase"] in ("probe_pending", "probe")
    _finish(dev, "aborted", reason, now_ts)
    if raised and reason != "manual":
        dev["trial"] = {**dev["trial"], "phase": "returning", "returned": now_ts}
        return "return"
    dev["trial"] = None
    return None


def _prediction(state, entity, phase, key):
    dev = _device(state, entity)
    return bool(
        dev
        and dev["trial"]
        and dev["trial"]["phase"] == phase
        and key not in dev["trial"]
    )


def needs_baseline_prediction(state, entity):
    """The joint model's room one quarter after the baseline start is missing."""
    return _prediction(state, entity, "baseline", "baseline_pred_c")


def set_baseline_prediction(state, entity, room_c):
    if needs_baseline_prediction(state, entity) and _number(room_c, -20, 60):
        state[entity]["trial"]["baseline_pred_c"] = room_c


def needs_counterfactual(state, entity):
    return _prediction(state, entity, "probe", "counterfactual_c")


def set_counterfactual(state, entity, room_c):
    """The joint model's room at the probe end, had the fan stayed at the old level."""
    if needs_counterfactual(state, entity) and _number(room_c, -20, 60):
        state[entity]["trial"]["counterfactual_c"] = room_c


def phase(state, entity):
    dev = _device(state, entity)
    return dev["trial"]["phase"] if dev and dev["trial"] else None


def _known(fan):
    return type(fan) in (int, float) and fan > 0


def step(
    state,
    entity,
    unit,
    *,
    now_ts,
    power,
    others,
    quiet=False,
    window=True,
    manual=False,
    delivered=None,
):
    """Advance a running trial. Returns "probe", "return" or None for the caller.

    ``delivered``: usable, non-echo fan feedback says the commanded level runs
    (True) or does not (False). The caller passes None while the fan settles
    after a change, while the unit is not actively heating (thermo-off) and
    without such feedback. Only judged probe ticks count. With fewer than
    MIN_JUDGED of them there is no judgement and the trial is exactly as
    without feedback. If at least NOT_DELIVERED_SHARE of them say the probe
    level did not run, the trial ends as ``not_delivered`` and teaches no
    effect. A completed trial records ``delivered`` only with a clear
    majority for delivery; a tie records nothing.

    ``manual``: the controller paused this unit after a change it did not make.
    It ends a baseline. Once the fan is raised only a third fan level counts as
    a manual change: a pause, an unknown reading or a switched-off unit leave
    the trial waiting to return the fan, however long that takes.
    """
    dev = _device(state, entity)
    if not dev or not dev["trial"]:
        return None
    trial = dev["trial"]
    current, low, high = unit["fan"], trial["from"], trial["to"]
    stage = trial["phase"]
    if stage in ("probe_pending", "probe", "returning"):
        if current == low and stage != "probe_pending":
            # Back at the original level, by us or anyone else.
            if stage == "probe":
                _finish(dev, "aborted", "interrupted", now_ts)
            dev["trial"] = None
            return None
        if _known(current) and current not in (low, high):
            return (
                abort(state, entity, "manual", now_ts)
                if stage != "returning"
                else _drop(dev)
            )
        if stage == "returning":
            return "return" if unit["mode"] == "heat" else None
    elif current == high:
        # A raised fan in the baseline: a probe written before a restart.
        return abort_raised(state, entity, "restart", now_ts)
    elif manual or (_known(current) and current != low):
        return abort(state, entity, "manual", now_ts)
    elif not _known(current):
        return abort(state, entity, "unavailable", now_ts)
    reason = (
        "off"
        if unit["mode"] != "heat"
        else "setpoint"
        if unit["setpoint_c"] != trial["setpoint_c"]
        else "band"
        if not unit["min_c"] <= unit["room_c"] <= unit["max_c"]
        else "quiet"
        if quiet
        else "window"
        if not window
        else None
    )
    if reason:
        action = abort(state, entity, reason, now_ts)
        return action if unit["mode"] == "heat" else None
    if [list(o) for o in others] != trial["others"]:
        trial["power_valid"] = False
    if stage == "baseline":
        _sample(trial, "baseline_w", power)
        if now_ts - trial["start"] >= BASELINE_S:
            predicted = trial.get("baseline_pred_c")
            trial["bias_k"] = (
                unit["room_c"] - predicted if predicted is not None else None
            )
            trial.update(phase="probe_pending", requested=now_ts)
            return "probe"
        return None
    if stage == "probe_pending":
        if current == high:
            trial.update(phase="probe", probe_at=now_ts, probe_room=unit["room_c"])
        elif now_ts - trial["requested"] >= CONFIRM_S:
            if current == low:
                # The unit never took the probe: nothing to hand back.
                _finish(dev, "aborted", "unconfirmed", now_ts)
                dev["trial"] = None
                return None
            return abort(state, entity, "unconfirmed", now_ts)
        else:
            return "probe"
        return None
    if delivered is not None:
        yes, no = trial.get("delivery", [0, 0])
        trial["delivery"] = [yes + (delivered is True), no + (delivered is False)]
    if now_ts - trial["probe_at"] >= PROBE_S - BASELINE_S:
        # The compressor has settled: compare the last quarter with the baseline.
        _sample(trial, "probe_w", power)
    if now_ts - trial["probe_at"] < PROBE_S:
        return None
    yes, no = trial.get("delivery", [0, 0])
    judged = yes + no >= MIN_JUDGED
    if judged and no >= NOT_DELIVERED_SHARE * (yes + no):
        # The fan never ran at the probe level: no evidence of "no effect".
        _finish(dev, "not_delivered", "fan_feedback", now_ts, delivery=[yes, no])
        dev["trial"] = {**trial, "phase": "returning", "returned": now_ts}
        return "return"
    counterfactual, bias = trial.get("counterfactual_c"), trial.get("bias_k")
    if counterfactual is None or bias is None:
        return abort(state, entity, "no_counterfactual", now_ts)
    # Remove the model's own error, measured over the baseline quarter.
    quarters = PROBE_S / 900
    rate = (unit["room_c"] - counterfactual) / quarters - bias
    watts = _power(trial)
    head = unit.get("head_c")
    offset = round(head - unit["room_c"], 3) if _number(head, -20, 60) else None
    _record(dev, trial, rate, watts)
    _finish(
        dev,
        "completed",
        None,
        now_ts,
        rate_k=rate,
        power_w=watts,
        head_offset_k=offset,
        fan=high,
        **({"delivered": True} if judged and yes > no else {}),
    )
    dev["trial"] = {**trial, "phase": "returning", "returned": now_ts}
    return "return"


def abort_raised(state, entity, reason, now_ts):
    dev = state[entity]
    _finish(dev, "aborted", reason, now_ts)
    dev["trial"] = {**dev["trial"], "phase": "returning", "returned": now_ts}
    return "return"


def _drop(dev):
    """A manual fan level after the trial ended: the user owns the fan now."""
    dev["trial"] = None
    return None


def _sample(trial, key, power):
    if _number(power, 0, 50000):
        total, squares, count = trial[key]
        trial[key] = [total + power, squares + power * power, count + 1]
    else:
        trial["power_valid"] = False


def _power(trial):
    """Mean power difference, or None when it is not precise enough to count."""
    if not trial["power_valid"]:
        return None
    stats = []
    for key in ("baseline_w", "probe_w"):
        total, squares, count = trial[key]
        if count < POWER_MIN_SAMPLES:
            return None
        mean = total / count
        variance = max(0.0, squares / count - mean * mean) * count / (count - 1)
        stats.append((mean, variance / count))
    (base, base_var), (probe, probe_var) = stats
    error = (base_var + probe_var) ** 0.5
    if error > POWER_MAX_ERROR_SHARE * max(base, 1.0):
        return None
    return round(probe - base, 1)


def _record(dev, trial, rate, watts):
    bins = dev["results"].setdefault(_pair(trial["from"], trial["to"]), {})
    n, mean, power_n, power = bins.get(trial["bin"], [0, 0.0, 0, 0.0])
    n = min(n + 1, MAX_COUNT)
    mean += (max(-5, min(5, rate)) - mean) / n
    if watts is not None:
        power_n += 1
        power += (max(-20000, min(20000, watts)) - power) / power_n
    bins[trial["bin"]] = [n, round(mean, 6), power_n, round(power, 3)]


def effect(state, entity, low, high, outdoor):
    """Proven effect of raising ``low`` to ``high`` in this weather, else None.

    Both the room and the power effect must be proven: consumption is always
    part of the decision, so an unmeasured cost never counts as free.
    """
    dev = _device(state, entity)
    if not dev or not _number(outdoor, -60, 60):
        return None
    record = dev["results"].get(_pair(low, high), {}).get(_bin(outdoor))
    if not record or record[0] < MIN_RESULTS or record[2] < MIN_RESULTS:
        return None
    return {"n": record[0], "rate_k": record[1], "power_w": record[3]}


def _relative(state, entity, ladder, outdoor, level):
    """Effect of ``level`` relative to the lowest level of its proven chain."""
    if level not in ladder:
        return None
    rate = watts = 0.0
    j = ladder.index(level)
    while j > 0:
        proven = effect(state, entity, ladder[j - 1], ladder[j], outdoor)
        if not proven:
            break
        rate += proven["rate_k"]
        watts += proven["power_w"]
        j -= 1
    return ladder[j], rate, watts


def wrap(state, predict, ladders):
    """Add proven fan effects to a room predictor for the planner.

    ``ladders``: ``{entity: [fan levels in percent, ascending]}``. Returns
    ``predict`` itself while no device has any proven level pair, so plans
    stay identical. Otherwise a unit whose planned fan has a proven chain is
    forecast at the chain's lowest level plus the measured power effect. The
    measured room effect applies only for as long as it was measured: the
    probe's quarters after a raise (``fan_quarters`` in the frame).
    """
    proven = any(
        record[0] >= MIN_RESULTS and record[2] >= MIN_RESULTS
        for entity in ladders
        if (dev := _device(state, entity))
        for bins in dev["results"].values()
        for record in bins.values()
    )
    if not proven:
        return predict
    measured = PROBE_S // 900

    def predictor(model, frame, actions):
        outdoor = frame.get("outdoor_c")
        frame_units = list(frame["units"])
        planned = list(actions)
        changes = {}
        for i, (u, a) in enumerate(zip(frame_units, planned, strict=True)):
            ladder = ladders.get(u["entity"])
            if not ladder or a["mode"] != "heat":
                continue
            chain = _relative(state, u["entity"], ladder, outdoor, a["fan"])
            if not chain or chain[0] == a["fan"]:
                continue
            reference, rate, watts = chain
            age = 0 if a["fan"] != u["fan"] else u.get("fan_quarters")
            if age is None or age >= measured:
                rate = 0.0
            changes[i] = (rate, watts)
            planned[i] = {**a, "fan": reference}
            if u["fan"]:
                frame_units[i] = {**u, "fan": reference}
        if not changes:
            return predict(model, frame, actions)
        result = predict(model, {**frame, "units": frame_units}, planned)
        if not result:
            return result
        probes = {}
        for i, u in enumerate(frame_units):
            rate = changes.get(i, (0.0, 0.0))[0]
            probes.setdefault(u.get("temperature") or u["entity"], []).append(rate)
        rooms = [
            t + sum(v) / len(v)
            for t, u in zip(result["rooms_c"], frame_units, strict=True)
            for v in (probes[u.get("temperature") or u["entity"]],)
        ]
        watts = result["power_w"] + sum(w for _, w in changes.values())
        return {**result, "rooms_c": rooms, "power_w": max(0.0, watts)}

    return predictor


def summary(state, entity, outdoor):
    """Compact diagnostics for one device."""
    dev = _device(state, entity)
    if not dev:
        return {"trials_24h": 0, "results": {}, "proven": {}}
    out = {
        "trials_24h": len(dev["starts"]),
        "results": {
            pair: {
                b: {
                    "n": r[0],
                    "rate_k": round(r[1], 4),
                    "power_n": r[2],
                    "power_w": round(r[3], 1),
                }
                for b, r in bins.items()
            }
            for pair, bins in dev["results"].items()
        },
        "proven": {},
    }
    if _number(outdoor, -60, 60):
        for pair, bins in dev["results"].items():
            record = bins.get(_bin(outdoor))
            if record and record[0] >= MIN_RESULTS:
                out["proven"][pair] = {
                    "rate_k": round(record[1], 4),
                    "power_w": round(record[3], 1)
                    if record[2] >= MIN_RESULTS
                    else None,
                }
    if dev["trial"]:
        out["trial"] = {k: dev["trial"][k] for k in ("phase", "from", "to", "start")}
    if dev["last"]:
        out["last"] = dev["last"]
    return out
