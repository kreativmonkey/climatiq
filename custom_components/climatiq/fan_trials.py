"""Bounded, JSON-persistable fan experiment ledger for one outdoor plant.

No HA imports, clocks, commands or persistence I/O. The adapter holds its lock,
persists this mutable dict, supplies measured total plant watts and eligibility,
and checks status after each tick. key must describe the SAME baseline/probe
pair and operating bin throughout baseline, probe and recovery (not actual fan
speed). Other equipment changes must call abort; this ledger cannot detect them.

Only positive, same-key report intervals <=75 s earn 5% exploration credit.
start reserves 900 s, after >=900 s contiguous baseline and sufficient budget.
There must be no tick between the fan request and confirmed start. The last
baseline report must be <=75 s old. Its room/power values anchor confirmation;
this short boundary interval is an estimate, not a fresh readback measurement.
Power is integrated trapezoidally between reports, clipped to exact windows.

At 900 s status.phase leaves probe and return_required becomes true. Adapter
must also enforce the 900 s deadline independently of ticks. restore confirms
baseline fan readback and starts recovery; it never commands a fan. Until then,
actual elapsed wall time is charged, including gaps/overruns, with no offline
credit. Hardware overrun can incur debt: credit_s may be negative. No new start
can exceed the earned budget. No software ledger can stop an unreturned fan.

Evaluate 900 s probe +900 s recovery against twice the preceding 900 s baseline.
Flat baselines are valid. Negative: >=10% more energy without >=0.10 K extra
warming versus twice baseline. Positive: >=0.10 K extra warming with <=5%
more energy, or >=5% energy saving with comparable warming (no more than
0.04 K less than twice baseline). Otherwise inconclusive. Comfort must remain
eligible in the adapter: no comfort bounds are passed into this ledger.
Outdoor span >2 K, room jumps >0.5 K,
gaps/changed keys invalidate; these are screening rules, not causal inference.
Positive/negative outcomes stop retries for that key. Inconclusive/aborted
outcomes require 1800,3600,...14400 additional eligible seconds for that key,
max four attempts. Recently observed, untried suitable keys take precedence.
Evidence is capped at 64 keys (fail closed for new keys), history at 12 results,
baseline at 128 reports; callers much faster than ~30 s may not qualify.
"""

import math

WINDOW = 900.0
MAX_GAP = 75.0


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _key(key):
    return isinstance(key, str) and 0 < len(key) <= 512


def _ledger(state):
    if not isinstance(state, dict):
        raise ValueError("state must be a mutable dict")
    if not state:
        state.update(
            version=1,
            phase="idle",
            suitable_s=0.0,
            spent_s=0.0,
            reserved_s=0.0,
            observed_at=0.0,
            last=None,
            baseline=[],
            trial=None,
            evidence={},
            recent=[],
        )
    if (
        state.get("version") != 1
        or state.get("phase") not in ("idle", "probe", "recovery")
        or any(
            not _finite(state.get(k)) or state[k] < 0
            for k in ("suitable_s", "spent_s", "reserved_s", "observed_at")
        )
        or not isinstance(state.get("evidence"), dict)
        or not isinstance(state.get("recent"), list)
        or not isinstance(state.get("baseline"), list)
    ):
        raise ValueError("invalid persisted ledger")


def _clock(now):
    if not _finite(now) or now < 0:
        raise ValueError("now must be a finite UTC epoch")


def _credit(state):
    return state["suitable_s"] * 0.05 - state["spent_s"] - state["reserved_s"]


def _evidence(state, key, now):
    if key not in state["evidence"] and len(state["evidence"]) < 64:
        state["evidence"][key] = {
            "suitable_s": 0.0,
            "attempts": 0,
            "result": None,
            "retry_s": 0.0,
            "last_seen": now,
        }
    entry = state["evidence"].get(key)
    if entry:
        entry["last_seen"] = now
    return entry


def _charge(state, now):
    state["observed_at"] = max(state["observed_at"], now)
    trial = state["trial"]
    if not trial or not trial["fan_out"]:
        return
    elapsed = max(0, now - trial["charged_at"])
    trial["charged_at"] = max(now, trial["charged_at"])
    state["spent_s"] += elapsed
    state["reserved_s"] = max(0, state["reserved_s"] - elapsed)


def _record(state, now, result, reason):
    trial = state["trial"]
    if trial["recorded"]:
        return
    trial["recorded"] = True
    entry = state["evidence"][trial["key"]]
    entry["result"] = result
    entry["retry_s"] = entry["suitable_s"] + min(
        14400, 1800 * 2 ** (entry["attempts"] - 1)
    )
    item = {
        "at": now,
        "key": trial["key"],
        "result": result,
        "reason": reason,
        "baseline_ws": trial["baseline"]["energy_ws"],
        "probe_ws": trial["probe"]["energy_ws"],
        "recovery_ws": trial["recovery"]["energy_ws"],
        "baseline_gain_c": trial["baseline"]["gain_c"],
        "probe_gain_c": trial["probe"]["gain_c"],
        "recovery_gain_c": trial["recovery"]["gain_c"],
    }
    state["recent"].append(item)
    del state["recent"][:-12]


def abort(state, now, reason):
    """Invalidate; return_required stays true until confirmed restore."""
    _ledger(state)
    _clock(now)
    _charge(state, now)
    if state["trial"]:
        _record(
            state,
            now,
            "aborted",
            reason[:48] if isinstance(reason, str) else "interference",
        )
        state["trial"]["aborted"] = True
        if not state["trial"]["fan_out"]:
            state["trial"] = None
            state["reserved_s"] = 0.0
    state["phase"] = "idle"
    state["baseline"] = []
    state["last"] = None


def _summary(points):
    if len(points) < 2 or points[-1][0] - points[0][0] < WINDOW:
        return None
    end = points[-1][0]
    energy = gain = 0.0
    for before, after in zip(points, points[1:]):
        start = max(before[0], end - WINDOW)
        seconds = after[0] - start
        if seconds <= 0:
            continue
        fraction = (start - before[0]) / (after[0] - before[0])
        watts = before[2] + fraction * (after[2] - before[2])
        energy += (watts + after[2]) * 0.5 * seconds
        gain += (after[1] - before[1]) * seconds / (after[0] - before[0])
    outdoor = [point[3] for point in points]
    return {
        "energy_ws": energy,
        "gain_c": gain,
        "outdoor_min": min(outdoor),
        "outdoor_max": max(outdoor),
    }


def ready(state, key, now):
    """Check only; start rechecks. Never selects or commands a candidate."""
    _ledger(state)
    _clock(now)
    if (
        not _key(key)
        or state["phase"] != "idle"
        or state["trial"]
        or now < state["observed_at"]
    ):
        return False
    last = state["last"]
    entry = state["evidence"].get(key)
    if (
        not last
        or last["key"] != key
        or not 0 <= now - last["point"][0] <= MAX_GAP
        or _credit(state) < WINDOW
        or not entry
        or entry["attempts"] >= 4
        or entry["result"] in ("positive", "negative")
        or entry["suitable_s"] < entry["retry_s"]
    ):
        return False
    if entry["attempts"] and any(
        other != key
        and candidate["attempts"] == 0
        and candidate["suitable_s"] >= WINDOW
        and 0 <= now - candidate["last_seen"] <= 3600
        for other, candidate in state["evidence"].items()
    ):
        return False
    baseline = _summary(state["baseline"])
    return bool(baseline and baseline["outdoor_max"] - baseline["outdoor_min"] <= 2)


def start(state, key, now):
    """On confirmed probe fan readback. Raise ValueError without a reservation."""
    if not ready(state, key, now):
        raise ValueError("trial not ready")
    state["reserved_s"] = WINDOW
    state["observed_at"] = now
    state["evidence"][key]["attempts"] += 1
    state["trial"] = {
        "key": key,
        "start": now,
        "charged_at": now,
        "fan_out": True,
        "aborted": False,
        "recorded": False,
        "baseline": _summary(state["baseline"]),
        "probe": {"seconds": 0.0, "energy_ws": 0.0, "gain_c": 0.0},
        "recovery": {"seconds": 0.0, "energy_ws": 0.0, "gain_c": 0.0},
        "restored_at": None,
    }
    state["last"]["point"][0] = now
    state["phase"] = "probe"
    state["baseline"] = []


def restore(state, now):
    """On confirmed baseline fan readback, not when requesting restoration."""
    _ledger(state)
    _clock(now)
    if now < state["observed_at"]:
        abort(state, now, "clock_reversal")
        return
    _charge(state, now)
    trial = state["trial"]
    if not trial or not trial["fan_out"]:
        return
    trial["fan_out"] = False
    state["reserved_s"] = 0.0
    last = state["last"]
    if (
        trial["aborted"]
        or now - trial["start"] < WINDOW
        or trial["probe"]["seconds"] < WINDOW
        or not last
        or not 0 <= now - last["point"][0] <= MAX_GAP
    ):
        abort(state, now, "invalid_or_early_restore")
        return
    trial["restored_at"] = now
    state["phase"] = "recovery"
    state["last"]["point"][0] = now


def _integrate(bucket, before, after, end):
    seconds = min(after[0], end) - before[0]
    if seconds <= 0:
        return
    fraction = seconds / (after[0] - before[0])
    watts = before[2] + fraction * (after[2] - before[2])
    bucket["seconds"] += seconds
    bucket["energy_ws"] += 0.5 * (before[2] + watts) * seconds
    bucket["gain_c"] += (after[1] - before[1]) * fraction


def _finish(state, now):
    trial = state["trial"]
    base = trial["baseline"]
    energy = trial["probe"]["energy_ws"] + trial["recovery"]["energy_ws"]
    gain = trial["probe"]["gain_c"] + trial["recovery"]["gain_c"]
    expected_energy, expected_gain = base["energy_ws"] * 2, base["gain_c"] * 2
    result, reason = "inconclusive", "insufficient_difference"
    improvement = gain - expected_gain
    if expected_energy <= 0:
        reason = "missing_baseline_energy"
    elif energy / expected_energy >= 1.1 - 1e-12 and improvement < 0.10 - 1e-9:
        result, reason = "negative", "energy_or_progress_harm"
    elif energy / expected_energy <= 1.05 + 1e-12 and improvement >= 0.10 - 1e-9:
        result, reason = "positive", "improved_warming_limited_energy"
    elif energy / expected_energy <= 0.95 + 1e-12 and improvement >= -0.04 - 1e-9:
        result, reason = "positive", "lower_energy_preserved_progress"
    _record(state, now, result, reason)
    state["trial"] = None
    state["phase"] = "idle"
    state["baseline"] = []


def tick(state, now, key, room_c, watts, outdoor_c):
    """Report eligibility or all None; invalid data/gaps immediately end probe."""
    _ledger(state)
    _clock(now)
    if now < state["observed_at"]:
        abort(state, now, "clock_reversal")
        return
    _charge(state, now)
    valid = (
        _key(key)
        and _finite(room_c)
        and -50 <= room_c <= 60
        and _finite(watts)
        and 0 <= watts <= 100000
        and _finite(outdoor_c)
        and -50 <= outdoor_c <= 60
    )
    if not valid:
        abort(state, now, "ineligible")
        return
    point = [now, room_c, watts, outdoor_c]
    last = state["last"]
    trial = state["trial"]
    if trial and trial["aborted"]:
        return
    entry = _evidence(state, key, now)
    if not last:
        state["last"] = {"key": key, "point": point}
        state["baseline"] = [point]
        return
    before = last["point"]
    elapsed = now - before[0]
    stable = (
        last["key"] == key
        and 0 < elapsed <= MAX_GAP
        and abs(room_c - before[1]) <= 0.5
        and abs(outdoor_c - before[3]) <= 2
    )
    if not stable:
        abort(state, now, "gap_or_change")
        if not state["trial"]:
            state["last"] = {"key": key, "point": point}
            state["baseline"] = [point]
        return
    if trial:
        base = trial["baseline"]
        base["outdoor_min"] = min(base["outdoor_min"], outdoor_c)
        base["outdoor_max"] = max(base["outdoor_max"], outdoor_c)
        if base["outdoor_max"] - base["outdoor_min"] > 2:
            abort(state, now, "outdoor_drift")
            return
    eligible_seconds = elapsed
    if trial:
        end = (
            trial["start"] + WINDOW
            if trial["fan_out"]
            else trial["restored_at"] + WINDOW
        )
        eligible_seconds = max(0, min(now, end) - before[0])
    state["suitable_s"] += eligible_seconds
    if entry:
        entry["suitable_s"] += eligible_seconds
    if trial:
        if trial["fan_out"]:
            _integrate(trial["probe"], before, point, trial["start"] + WINDOW)
            if now - trial["start"] >= WINDOW:
                state["phase"] = "recovery"
            if _credit(state) < 0:
                abort(state, now, "budget_exhausted")
                return
        else:
            _integrate(trial["recovery"], before, point, trial["restored_at"] + WINDOW)
            if trial["recovery"]["seconds"] >= WINDOW:
                _finish(state, now)
    else:
        points = state["baseline"]
        points.append(point)
        while len(points) > 2 and points[1][0] <= now - WINDOW:
            points.pop(0)
        del points[:-128]
        if max(p[3] for p in points) - min(p[3] for p in points) > 2:
            state["baseline"] = [point]
    state["last"] = {"key": key, "point": point}


def status(state, key):
    """Small JSON diagnostics; inspect return_required even when phase=idle."""
    _ledger(state)
    trial = state["trial"]
    entry = state["evidence"].get(key) if _key(key) else None
    return {
        "phase": state["phase"],
        "credit_s": _credit(state),
        "return_required": bool(
            trial and trial["fan_out"] and state["phase"] != "probe"
        ),
        "probe_deadline": trial["start"] + WINDOW
        if trial and trial["fan_out"]
        else None,
        "spent_s": state["spent_s"],
        "reserved_s": state["reserved_s"],
        "suitable_s": state["suitable_s"],
        "last_result": entry["result"] if entry else None,
        "attempts": entry["attempts"] if entry else 0,
        "recent": [dict(item) for item in state["recent"][-3:]],
    }
