"""Joint 15-minute response of a heating multi-split, with no I/O.

One recursive ridge regression predicts all room deltas and *one* meter.
Features describe the observed controls, their changes and interactions. They
are associations in closed-loop operation, not causal estimates. Unsupported
settings retain conservative priors. Only stable, disjoint intervals train.
"""

from collections import defaultdict
from math import sumprod

STEP = 900
MAX_GAP = 330
MAX_SUPPORT = 2048
RIDGE = 12.0
# About 1,000 observed quarters of memory. Bound uncertainty at the original
# ridge prior so rarely excited features cannot acquire an unbounded gain.
FORGETTING = 0.999


class InvalidModel(ValueError):
    """The stored regression cannot be updated safely."""


def _clip(x, lo, hi):
    return min(hi, max(x, lo))


def _number(x, lo, hi):
    return type(x) in (float, int) and lo <= x <= hi


def _dimension(n):
    return 6 + 16 * n + n * (n - 1) // 2


def migrate(state, entities):
    """Expand only a verified v1 model. Preserve the full learned covariance."""
    if not state or not valid_state(state, entities, legacy=True):
        return
    n = len(entities)
    size = _dimension(n)
    for row in state["weights"]:
        row.extend([0.0] * n)
    for matrix in [state["covariance"], *state.get("other_covariances", [])]:
        for row in matrix:
            row.extend([0.0] * n)
        for i in range(size - n, size):
            row = [0.0] * size
            row[i] = 1 / RIDGE
            matrix.append(row)
    reset_pending(state)
    state["schema"] = 2


def valid_state(state, entities, *, legacy=False):
    """Check durable fields before restore. Always discard pending on reload."""
    if state == {}:
        return True
    entities = sorted(entities)
    n = len(entities)
    size = _dimension(n) - (n if legacy else 0)

    def matrix(rows, count, bound):
        return (
            isinstance(rows, list)
            and len(rows) == count
            and all(
                isinstance(row, list)
                and len(row) == size
                and all(_number(v, -bound, bound) for v in row)
                for row in rows
            )
        )

    def covariance(rows):
        return matrix(rows, size, 1) and all(
            0 < row[i] <= 1 / RIDGE for i, row in enumerate(rows)
        )

    return (
        isinstance(state, dict)
        and state.get("schema") == (1 if legacy else 2)
        and state.get("entities") == entities
        and type(state.get("samples")) is int
        and state["samples"] >= 0
        and isinstance(state.get("target_samples"), list)
        and len(state["target_samples"]) == n + 1
        and all(
            type(v) is int and 0 <= v <= state["samples"]
            for v in state["target_samples"]
        )
        and matrix(state.get("weights"), n + 1, 100)
        and covariance(state.get("covariance"))
        and (
            "other_covariances" not in state
            or (
                isinstance(state["other_covariances"], list)
                and len(state["other_covariances"]) == n
                and all(covariance(rows) for rows in state["other_covariances"])
            )
        )
        and isinstance(state.get("support"), dict)
        and len(state["support"]) <= MAX_SUPPORT
        and all(
            isinstance(k, str)
            and len(k) <= 256
            and type(v) is int
            and 0 < v <= state["samples"]
            for k, v in state["support"].items()
        )
    )


def reset_pending(state):
    """A restart or a missing measurement breaks the attribution chain."""
    state.pop("pending", None)


def _new(entities):
    n = len(entities)
    size = _dimension(n)
    covariance = [[0.0] * size for _ in range(size)]
    for i, row in enumerate(covariance):
        row[i] = 1 / RIDGE
    return dict(
        schema=2,
        entities=entities,
        samples=0,
        target_samples=[0] * (n + 1),
        support={},
        covariance=covariance,
        weights=[[0.0] * size for _ in range(n + 1)],
    )


def _features(frame, actions):
    """Inputs at origin only. Canonical order keeps device identity stable."""
    old = {u["entity"]: u for u in frame["units"]}
    outdoor = frame["outdoor_c"]
    cold = _clip((10 - outdoor) / 15, -1, 2)
    metered = frame.get("power_fresh", True) and frame["power_w"] is not None
    power = _clip(frame["power_w"] / 1000, 0, 6) if metered else 0.0
    mask = [float(a["mode"] == "heat") for a in actions]
    count = sum(mask)
    running = float(count > 0)
    x = [1.0, cold, power, running, running * cold, float(not metered)]
    started = not any(u["mode"] == "heat" for u in old.values())
    watts = 15 if not count else 320 + 160 * cold + 110 * count + 280 * started
    prior = []
    contexts = ["m" + "".join(str(int(v)) for v in mask)]
    for i, a in enumerate(actions):
        u = old[a["entity"]]
        t = u["room_c"]
        trend = _clip(u["trend"], -0.6, 0.6)
        on = mask[i]
        was = float(u["mode"] == "heat")
        fan = on * a["fan"] / 100
        gap = on * _clip(a["setpoint_c"] - t, -4, 5)
        step = _clip(a["setpoint_c"] - u["setpoint_c"], -2, 2) if on and was else 0
        speed = (fan - u["fan"] / 100) if on and was and a["fan"] and u["fan"] else 0
        # Opposite directions have separate coefficients. Joint features allow
        # the same setpoint move to act differently at other fan levels/weather.
        x.extend(
            (
                (t - 22) / 3,
                trend * 3,
                on,
                on - was,
                gap / 2,
                fan,
                fan * gap,
                max(step, 0),
                min(step, 0),
                step * fan,
                step * cold,
                step * fan * cold,
                max(speed, 0) * 2,
                min(speed, 0) * 2,
                speed * cold,
            )
        )
        x.extend(on * other for other in mask[:i])
        heat = on * _clip(0.10 + 0.04 * gap + 0.07 * (fan or 0.2), 0.015, 0.35)
        prior.append(0.25 * trend + 0.004 * (outdoor - t) + heat)
        watts += on * (100 * max(0, gap) + 60 * (fan or 0.2))
        contexts.append(
            f"{i}/{int(on)}/{int(on - was)}/{round(fan * 10)}/{step:g}/{round(speed * 10)}/{int(outdoor // 5)}"
        )
        if on and a.get("quiet") is True:
            contexts[-1] += "/quiet"
    # Append in canonical entity order, after all pre-existing interactions.
    x.extend(
        on * float(a.get("quiet") is True) for on, a in zip(mask, actions, strict=True)
    )
    if count and not started and metered:
        watts = 0.65 * watts + 0.35 * frame["power_w"]
    prior.append(watts / 1000)
    return x, prior, contexts


def _estimate(state, x, prior, contexts):
    support = state.get("support", {})
    least = min(support.get(k, 0) for k in contexts)
    if state:
        least = min(least, *state["target_samples"])
    confidence = least / (least + 12)
    values = list(prior)
    for i, weights in enumerate(state.get("weights", ())):
        values[i] += sumprod(weights, x)
    return values, confidence


def _air_delta(unit):
    rate = unit.get("air_k_h")
    if _number(rate, -0.75, 0.75):
        return _clip(rate * 0.25, -0.10, 0.10)
    return 0.0


def _air_trial(state, unit):
    """Independently check incremental value against the existing split predictor."""
    trials = state.get("air_trials", {})
    record = trials.get(unit["entity"], {}) if isinstance(trials, dict) else {}
    if not isinstance(record, dict) or record.get("source") != unit.get("air_source"):
        return []
    pairs = record.get("errors", [])
    if (
        not isinstance(pairs, list)
        or len(pairs) > 96
        or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(_number(v, 0, 10) for v in pair)
            for pair in pairs
        )
    ):
        return []
    return pairs


def air_correction(state, unit):
    if not (delta := _air_delta(unit)):
        return 0.0
    pairs = _air_trial(state, unit)
    # The split model may already explain the disturbance through room trends.
    if len(pairs) < 24 or sum(p[1] for p in pairs) >= 0.95 * sum(p[0] for p in pairs):
        return 0.0
    return delta


def predict(state, frame, actions):
    """Forecast the next 15 minutes in caller order, without mutating state."""
    ordered = sorted(actions, key=lambda a: a["entity"])
    entities = [a["entity"] for a in ordered]
    if state and state["entities"] != entities:
        raise ValueError("Mismatched multi-split model")
    values, confidence = _estimate(state, *_features(frame, ordered))
    units = frame["units"]
    changes = {key: _clip(values[i], -0.65, 0.65) for i, key in enumerate(entities)}
    # Two heads can serve the same physical sensor. Feedback into the next
    # rollout step must keep a single temperature for that probe.
    rooms = defaultdict(list)
    for u in units:
        rooms[u.get("temperature") or u["entity"]].append(
            u["room_c"]
            + _clip(changes[u["entity"]] + air_correction(state, u), -0.65, 0.65)
        )
    predicted = {key: sum(temps) / len(temps) for key, temps in rooms.items()}
    watts = 1000 * values[-1]
    if (
        frame.get("power_fresh", True)
        and frame["power_w"] is not None
        and all(u["mode"] == a["mode"] for u, a in zip(units, actions, strict=True))
    ):
        # The compressor has inertia. Temper the regression toward the latest
        # reading when no head has joined or left the active combination.
        watts = 0.6 * watts + 0.4 * frame["power_w"]
    return {
        "rooms_c": [predicted[u.get("temperature") or u["entity"]] for u in units],
        "power_w": _clip(watts, 0, 12000),
        "confidence": confidence,
    }


def _gain(cov, x):
    px = [sumprod(row, x) for row in cov]
    denominator = FORGETTING + sumprod(px, x)
    if denominator < FORGETTING:
        raise InvalidModel("Invalid MPC covariance")
    gain = [v / denominator for v in px]
    # Scale both axes together to preserve positive definiteness at the cap.
    scales = []
    for i, row in enumerate(cov):
        variance = (row[i] - gain[i] * px[i]) / FORGETTING
        if not variance > 0:
            raise InvalidModel("Invalid MPC covariance")
        scales.append(min(1.0, (RIDGE * variance) ** -0.5))
    for i, row in enumerate(cov):
        row[:] = [
            (v - gain[i] * w) / FORGETTING * scales[i] * scale
            for v, w, scale in zip(row, px, scales, strict=True)
        ]
        row[i] = min(row[i], 1 / RIDGE)
        # Forgetting amplifies roundoff in the antisymmetric part. Both rows
        # are updated by this point, so restore symmetry for each pair once.
        for j in range(i):
            row[j] = cov[j][i] = (row[j] + cov[j][i]) / 2
    return gain


def _update(state, x, prior, contexts, targets):
    """Split the legacy shared prior before the first target-specific update."""
    cov = state["covariance"]
    if "other_covariances" not in state:
        state["other_covariances"] = [[r.copy() for r in cov] for _ in targets[1:]]
    covariances = [cov, *state["other_covariances"]]
    for i, row in enumerate(state["weights"]):
        if targets[i] is None:
            continue
        gain = _gain(covariances[i], x)
        state["target_samples"][i] += 1
        error = targets[i] - prior[i] - sumprod(row, x)
        row[:] = [v + error * w for v, w in zip(row, gain, strict=True)]
    state["samples"] += 1
    support = state["support"]
    for k in contexts:
        support[k] = support.pop(k, 0) + 1
        if len(support) > MAX_SUPPORT:
            del support[next(iter(support))]


def _snapshot(frame):
    ts = frame["ts"]
    if not (
        _number(ts, 0, 1e11)
        and _number(frame["outdoor_c"], -60, 60)
        and (frame["power_w"] is None or _number(frame["power_w"], 0, 50000))
        and frame["units"]
    ):
        return None
    units = []
    for u in sorted(frame["units"], key=lambda u: u["entity"]):
        if not (
            u["mode"] in ("off", "heat")
            and _number(u["setpoint_c"], 16, 30)
            and _number(u["room_c"], -20, 60)
            and _number(u["trend"], -3, 3)
            and _number(u["fan"], 0, 100)
            and type(u.get("quiet", False)) is bool
            and _number(u["reported_ts"], ts - 1800, ts)
        ):
            return None
        units.append(
            {
                k: u.get(k, False) if k == "quiet" else u.get(k)
                for k in (
                    "temperature",
                    "entity",
                    "mode",
                    "setpoint_c",
                    "fan",
                    "quiet",
                    "room_c",
                    "trend",
                    "reported_ts",
                    "air_k_h",
                    "air_source",
                )
            }
        )
        # Optional audit input for device_response. The model never reads it.
        head, head_ts = u.get("head_c"), u.get("head_ts")
        if _number(head, -20, 60) and _number(head_ts, 0, ts):
            units[-1].update(head_c=head, head_ts=head_ts)
        # Optional fan feedback evidence for device_response, likewise unread.
        if type(u.get("fan_active")) is bool:
            units[-1]["fan_active"] = u["fan_active"]
    return dict(
        ts=ts,
        outdoor_c=frame["outdoor_c"],
        power_w=frame["power_w"] if frame.get("power_fresh", True) else None,
        units=units,
    )


def _signature(units):
    return [
        (u["setpoint_c"], u["fan"], u["quiet"]) if u["mode"] == "heat" else None
        for u in units
    ]


def _finish(state, pending, current, elapsed):
    origin, actions = pending["origin"], pending["actions"]
    deltas = []
    for u, v in zip(current["units"], origin["units"], strict=True):
        delta = u["room_c"] - v["room_c"]
        usable = (
            abs(delta) <= 1.5
            and u["reported_ts"] > v["reported_ts"]
            and current["ts"] - u["reported_ts"] <= 900
            and origin["ts"] - v["reported_ts"] <= 900
        )
        deltas.append(delta if usable else None)
    energy = pending["energy_ws"]
    average = energy / elapsed if energy is not None else None
    if average is None and all(d is None for d in deltas):
        return None
    prediction = pending["prediction"]
    if any(_air_delta(unit) for unit in origin["units"]):
        base = predict({**state, "air_trials": {}}, origin, actions)
        for unit, delta, expected in zip(
            origin["units"], deltas, base["rooms_c"], strict=True
        ):
            if (
                unit["entity"] in pending.get("unstable_air", [])
                or delta is None
                or not (change := _air_delta(unit))
            ):
                continue
            error = unit["room_c"] + delta - expected
            # Validate the same bounded temperature change used in prediction.
            change = _clip(expected + change - unit["room_c"], -0.65, 0.65) - (
                expected - unit["room_c"]
            )
            pairs = _air_trial(state, unit)
            state.setdefault("air_trials", {})[unit["entity"]] = {
                "source": unit.get("air_source"),
                "last": current["ts"],
                "errors": [*pairs[-95:], [abs(error), abs(error - change)]],
            }
    _update(
        state,
        *_features(origin, actions),
        [*deltas, average / 1000 if average is not None else None],
    )
    return dict(
        origin=origin,
        elapsed_s=elapsed,
        actions=actions,
        prediction=prediction,
        deltas=deltas,
        power_w=average,
    )


def observe(state, frame):
    """Train after a stable quarter hour. Return pre-update predictions for audit."""
    current = _snapshot(frame)
    if not current:
        reset_pending(state)
        return None
    units = current["units"]
    entities = [u["entity"] for u in units]
    if not state:
        state.update(_new(entities))
    if state["entities"] != entities:
        raise ValueError("Mismatched multi-split model")
    ts = current["ts"]
    trials = state.get("air_trials", {})
    if not isinstance(trials, dict):
        state.pop("air_trials", None)
        trials = {}
    for entity, trial in list(trials.items()):
        if not isinstance(trial, dict) or not _number(
            trial.get("last"), ts - 14 * 86400, ts
        ):
            trials.pop(entity)
    pending = state.get("pending")
    previous = units
    result = None
    if pending and ts <= pending["last"]:
        return None
    if pending and ts - pending["last"] <= MAX_GAP:
        previous = pending["actions"]
        elapsed = ts - pending["origin"]["ts"]
        changed = _signature(units) != _signature(previous)
        # A missing report, new sensor mapping or large stage change invalidates
        # only this air trial. The actual HVAC response can still be learned.
        for start, end in zip(pending["origin"]["units"], units, strict=True):
            if _air_delta(start) and (
                start.get("air_source") != end.get("air_source")
                or _air_delta(start) * _air_delta(end) <= 0
                or abs(_air_delta(start) - _air_delta(end)) > 0.025
            ):
                skipped = pending.setdefault("unstable_air", [])
                if start["entity"] not in skipped:
                    skipped.append(start["entity"])
        if current["power_w"] is None or changed:
            # At a boundary switch the last meter bin may already reflect
            # the new setting. The room endpoint remains usable.
            pending["energy_ws"] = None
        elif pending["energy_ws"] is not None:
            pending["energy_ws"] += (ts - pending["last"]) * current["power_w"]
        pending["last"] = ts
        if elapsed < STEP and not changed:
            return None
        if STEP <= elapsed <= STEP + 60:
            result = _finish(state, pending, current, elapsed)
    # Use the measured settings before the transition, but temperatures and
    # meter at its origin. Never train from a requested or simulated action.
    origin = {
        **current,
        "units": [
            {
                **u,
                "mode": v["mode"],
                "setpoint_c": v["setpoint_c"],
                "fan": v["fan"],
                "quiet": v["quiet"],
            }
            for u, v in zip(units, previous, strict=True)
        ],
    }
    # Freeze before any outcome is available, even if a later report
    # expires the optional ventilation evidence.
    state["pending"] = dict(
        origin=origin,
        actions=units,
        prediction=predict(state, origin, units),
        last=ts,
        energy_ws=0.0,
    )
    return result
