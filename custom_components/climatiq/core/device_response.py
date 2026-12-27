"""Per-device response of an indoor unit to its setpoint, with no I/O.

Many heads regulate on their own return-air probe, which can read well above
the room at low fan. They deliver heat only once the setpoint clears that
probe by some margin. Nothing here assumes such behaviour. For each device it
learns the probe offset per fan bin, then tests a grid of hinges on the base
MPC model's residuals. A threshold counts only after its pre-update
predictions beat both the base model and the best single straight line on
held-out quarters, with more effect above the threshold than below. Until then
every public estimate is neutral. Linear devices stay neutral.

State: ``{entity: device}``, JSON-serialisable. Rolling scores decay with a
time constant of WINDOW heated quarters instead of storing raw quarters.
"""

from math import ceil, floor, isfinite, sqrt

SCHEMA = 3
# Wide enough that a learned threshold is not imposed by the grid.
THETAS = tuple(i / 4 for i in range(-8, 17))
WINDOW = 96
DECAY = 1 - 1 / WINDOW
MIN_PAIRS = 32
MIN_SIDE = 8
RATIO = 0.9
RIDGE = 24.0
FORGETTING = 0.999
PROVEN = 24
STABLE_S = 1800
HEAD_FRESH_S = 900
MAX_RESIDUAL = 0.65
MAX_COUNT = 10**6
MAX_DRIVE = 20.0
# Planner response targets: learned residual of 0.2 and 0.6 K per hour.
GENTLE_K = 0.05
STRONG_K = 0.15
# Trained drive range: decaying 5 % and 95 % quantiles. A step of 0.1 K moves
# a bound outward by 0.095 K per quarter beyond it and inward by 0.005 K per
# quarter inside, so one outlier cannot widen it and old extremes fade.
RANGE_QUANTILE = 0.05
RANGE_STEP_K = 0.1


def _number(x, lo, hi):
    return type(x) in (float, int) and isfinite(x) and lo <= x <= hi


def _clip(x, lo, hi):
    return min(hi, max(x, lo))


def _dot(w, x):
    return sum(a * b for a, b in zip(w, x, strict=True))


def _fit(n):
    """Recursive ridge: weights and covariance with prior 1/RIDGE."""
    return {
        "w": [0.0] * n,
        "p": [[1 / RIDGE if i == j else 0.0 for j in range(n)] for i in range(n)],
    }


def _new(source):
    return {
        "schema": SCHEMA,
        "source": source,
        "offsets": {},
        # c + a·min(e−θ, 0) + b·max(e−θ, 0), with decayed squared error and
        # decayed counts of drives below (lo) and above (hi) the threshold.
        "fits": [{**_fit(3), "sq": 0.0, "lo": 0.0, "hi": 0.0} for _ in THETAS],
        # The kink-free alternative c + s·e.
        "line": _fit(2),
        # Decayed sums of absolute pre-update errors.
        "totals": {"n": 0, "weight": 0.0, "base": 0.0, "corrected": 0.0, "line": 0.0},
        # [drive, |base|, |corrected|, |line|] of the latest heated quarter.
        "last": None,
    }


def _valid_fit(fit, n):
    if not isinstance(fit, dict):
        return False
    w, p = fit.get("w"), fit.get("p")
    return (
        isinstance(w, list)
        and len(w) == n
        and all(_number(v, -5, 5) for v in w)
        and isinstance(p, list)
        and len(p) == n
        and all(
            isinstance(row, list)
            and len(row) == n
            and all(_number(v, -1, 1) for v in row)
            for row in p
        )
        and all(1e-12 <= p[i][i] <= 1 / RIDGE for i in range(n))
        and all(
            abs(p[i][j] - p[j][i]) <= 1e-12
            and p[i][j] ** 2 <= p[i][i] * p[j][j] * (1 + 1e-9)
            for i in range(n)
            for j in range(i)
        )
    )


def _valid_device(dev):
    if not isinstance(dev, dict) or dev.get("schema") != SCHEMA:
        return False
    source, offsets, fits = dev.get("source"), dev.get("offsets"), dev.get("fits")
    totals, last, run = dev.get("totals"), dev.get("last"), dev.get("run")
    return (
        (source is None or (isinstance(source, str) and len(source) <= 256))
        and isinstance(offsets, dict)
        and all(
            k in {str(i) for i in range(11)}
            and isinstance(v, list)
            and len(v) == 2
            and type(v[0]) is int
            and 0 < v[0] <= MAX_COUNT
            and _number(v[1], -10, 10)
            for k, v in offsets.items()
        )
        and isinstance(fits, list)
        and len(fits) == len(THETAS)
        and all(
            _valid_fit(f, 3)
            and _number(f.get("sq"), 0, 1e6)
            and _number(f.get("lo"), 0, WINDOW + 1)
            and _number(f.get("hi"), 0, WINDOW + 1)
            for f in fits
        )
        and _valid_fit(dev.get("line"), 2)
        and isinstance(totals, dict)
        and type(totals.get("n")) is int
        and 0 <= totals["n"] <= MAX_COUNT
        and _number(totals.get("weight"), 1 if totals["n"] else 0, WINDOW + 1)
        and all(_number(totals.get(k), 0, 1e6) for k in ("base", "corrected", "line"))
        and (
            last is None
            or (
                isinstance(last, list)
                and len(last) == 4
                and _number(last[0], -MAX_DRIVE, MAX_DRIVE)
                and all(_number(v, 0, 10) for v in last[1:])
            )
        )
        and type(dev.get("shared", False)) is bool
        and (
            "activity" not in dev
            or (
                isinstance(dev["activity"], dict)
                and set(dev["activity"]) == {"active", "idle"}
                and all(_number(v, 0, WINDOW + 1) for v in dev["activity"].values())
            )
        )
        and (
            "range" not in dev
            or (
                isinstance(dev["range"], list)
                and len(dev["range"]) == 2
                and _number(dev["range"][0], -MAX_DRIVE, MAX_DRIVE)
                and _number(dev["range"][1], dev["range"][0], MAX_DRIVE)
            )
        )
        and (
            run is None
            or (
                isinstance(run, dict)
                and _number(run.get("end"), 0, 1e11)
                and _number(run.get("since"), 0, run["end"])
                and isinstance(run.get("key"), list)
                and len(run["key"]) == 3
            )
        )
    )


def valid_state(state):
    """Check a restored state. Callers discard it entirely when invalid."""
    return isinstance(state, dict) and all(
        isinstance(k, str) and _valid_device(v) for k, v in state.items()
    )


def restore(state):
    """Keep each valid device record from a stored state, drop the rest."""
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(k, str) and _valid_device(v)}


def _bin(fan):
    return int(_clip(round((fan or 0) / 10), 0, 10))


def _offset(dev, fan):
    proven = [
        (abs(int(k) - _bin(fan)), int(k), v[1])
        for k, v in dev["offsets"].items()
        if v[0] >= PROVEN
    ]
    return min(proven)[2] if proven else None


def _learn_offset(dev, fan, sample):
    if not -8 <= sample <= 8:
        return
    count, mean = dev["offsets"].get(str(_bin(fan)), [0, sample])
    if count >= 8:
        # Robust running mean: a transient cannot drag a settled bin far.
        sample = _clip(sample, mean - 1.5, mean + 1.5)
    count = min(count + 1, MAX_COUNT)
    mean += (sample - mean) / min(count, 256)
    dev["offsets"][str(_bin(fan))] = [count, round(mean, 6)]


def _hinge(e, theta):
    return [1.0, min(e - theta, 0.0), max(e - theta, 0.0)]


def _rls(fit, x, target):
    w, p = fit["w"], fit["p"]
    n = len(x)
    px = [_dot(row, x) for row in p]
    gain = [v / (FORGETTING + _dot(px, x)) for v in px]
    error = target - _dot(w, x)
    w[:] = [_clip(v + g * error, -5, 5) for v, g in zip(w, gain, strict=True)]
    q = [[(p[i][j] - gain[i] * px[j]) / FORGETTING for j in range(n)] for i in range(n)]
    # Bound uncertainty at the prior. Scaling both axes keeps it positive definite.
    s = [
        min(1.0, sqrt(1 / (RIDGE * q[i][i]))) if q[i][i] > 0 else 1.0 for i in range(n)
    ]
    for i in range(n):
        q[i][i] = _clip(q[i][i] * s[i] * s[i], 1e-12, 1 / RIDGE)
    for i in range(n):
        for j in range(i):
            v = (q[i][j] + q[j][i]) / 2 * s[i] * s[j]
            bound = sqrt(q[i][i] * q[j][j])
            q[i][j] = q[j][i] = _clip(v, -bound, bound)
    fit["p"] = q


def _predict(fit, x):
    return _clip(_dot(fit["w"], x), -MAX_RESIDUAL, MAX_RESIDUAL)


def _best(dev):
    if not dev["totals"]["n"]:
        return None
    return min(range(len(THETAS)), key=lambda i: (dev["fits"][i]["sq"], i))


def _train(dev, e, target):
    e = _clip(e, -MAX_DRIVE, MAX_DRIVE)
    best = _best(dev)
    # Score every candidate with its prediction made before this update.
    estimates = [_predict(f, _hinge(e, t)) for f, t in zip(dev["fits"], THETAS)]
    corrected = abs(target - (estimates[best] if best is not None else 0.0))
    line = abs(target - _predict(dev["line"], [1.0, e]))
    for fit, theta, estimate in zip(dev["fits"], THETAS, estimates, strict=True):
        fit["sq"] = DECAY * fit["sq"] + (target - estimate) ** 2
        fit["lo"] = DECAY * fit["lo"] + (e < theta)
        fit["hi"] = DECAY * fit["hi"] + (e > theta)
        _rls(fit, _hinge(e, theta), target)
    _rls(dev["line"], [1.0, e], target)
    totals = dev["totals"]
    totals["n"] = min(totals["n"] + 1, MAX_COUNT)
    totals["weight"] = DECAY * totals["weight"] + 1
    for key, value in (("base", abs(target)), ("corrected", corrected), ("line", line)):
        totals[key] = DECAY * totals[key] + value
    dev["last"] = [round(v, 5) for v in (e, abs(target), corrected, line)]
    dev["range"] = _track_range(dev.get("range"), e)


def _track_range(bounds, e):
    if bounds is None:
        return [round(e, 5), round(e, 5)]
    low, high = bounds
    q, step = RANGE_QUANTILE, RANGE_STEP_K
    low += step * (-(1 - q) if e < low else q)
    high += step * ((1 - q) if e > high else -q)
    if low > high:
        low = high = (low + high) / 2
    return [
        round(_clip(low, -MAX_DRIVE, MAX_DRIVE), 5),
        round(_clip(high, -MAX_DRIVE, MAX_DRIVE), 5),
    ]


def _status(dev):
    if dev.get("shared"):
        return "shared_sensor"
    totals = dev["totals"]
    best = _best(dev)
    if totals["n"] < MIN_PAIRS or best is None:
        return "collecting"
    if best in (0, len(THETAS) - 1):
        # The best kink may lie outside the grid. Nothing is resolved.
        return "unresolved"
    fit = dev["fits"][best]
    if min(fit["lo"], fit["hi"]) < MIN_SIDE:
        return "collecting"
    _, a, b = fit["w"]
    corrected = totals["corrected"]
    # A real kink: more effect above the threshold, and better than any line.
    return (
        "validated"
        if b > a
        and totals["base"] > 0
        and corrected <= RATIO * totals["base"]
        and corrected <= RATIO * totals["line"]
        else "rejected"
    )


def observe(state, result):
    """Learn from one finished MPC quarter (``mpc_learning.observe`` result).

    The base prediction in ``result`` was made before the base model updated.
    """
    if not result:
        return
    origin, actions = result["origin"], result["actions"]
    present = {u["entity"] for u in origin["units"]}
    for entity in list(state):
        if entity not in present or not _valid_device(state[entity]):
            del state[entity]
    start = origin["ts"]
    end = start + result["elapsed_s"]
    heated = [
        o.get("temperature") or o["entity"]
        for o, a in zip(origin["units"], actions, strict=True)
        if o["mode"] == a["mode"] == "heat"
    ]
    for i, (o, a) in enumerate(zip(origin["units"], actions, strict=True)):
        entity = o["entity"]
        dev = state.get(entity)
        if dev is None or dev["source"] != o.get("temperature"):
            dev = state[entity] = _new(o.get("temperature"))
        key = [a["mode"], a["setpoint_c"], a["fan"]]
        run = dev.get("run")
        since = (
            run["since"]
            if run and abs(run["end"] - start) <= 60 and run["key"] == key
            else start
        )
        dev["run"] = {"end": end, "key": key, "since": since}
        if a["mode"] != "heat" or o["mode"] != "heat":
            continue
        if type(o.get("fan_active")) is bool:
            # Optional fan feedback: whether the unit was actually delivering.
            # Recorded as evidence only; the learned response does not use it.
            seen = dev.setdefault("activity", {"active": 0.0, "idle": 0.0})
            for name, hit in (
                ("active", o["fan_active"]),
                ("idle", not o["fan_active"]),
            ):
                seen[name] = round(DECAY * seen[name] + hit, 6)
        room = o["room_c"]
        head = o.get("head_c")
        if (
            start - since >= STABLE_S
            and _number(head, -20, 60)
            and _number(o.get("head_ts"), start - HEAD_FRESH_S, start)
            and _number(o.get("reported_ts"), start - HEAD_FRESH_S, start)
        ):
            _learn_offset(dev, a["fan"], head - room)
        # Two heating heads on one thermometer share one residual. Learning a
        # threshold from it would attribute the other head's effect.
        dev["shared"] = heated.count(o.get("temperature") or entity) > 1
        if dev["shared"]:
            continue
        delta = result["deltas"][i]
        predicted = result["prediction"]["rooms_c"][i]
        offset = _offset(dev, a["fan"])
        # Without a proven offset the drive is unknown. Train nothing yet.
        if delta is None or not _number(predicted, -20, 60) or offset is None:
            continue
        target = _clip(delta - (predicted - room), -1.5, 1.5)
        _train(dev, a["setpoint_c"] - (room + offset), target)


def _device(state, entity):
    dev = state.get(entity) if isinstance(state, dict) else None
    return dev if _valid_device(dev) else None


def learn_offset(state, entity, source, fan, sample):
    """Add one head-minus-room sample at ``fan``, e.g. from a settled fan trial."""
    dev = _device(state, entity)
    if dev is None or dev["source"] != source:
        dev = state[entity] = _new(source)
    if _number(sample, -8, 8) and _number(fan, 0, 100):
        _learn_offset(dev, fan, sample)


def offset(state, entity, fan):
    """Learned head minus room in K. Nearest proven fan bin, else 0."""
    dev = _device(state, entity)
    return (dev and _offset(dev, fan)) or 0.0


def drive(state, entity, setpoint, room, fan):
    """Setpoint above the head temperature the unit itself regulates on."""
    return setpoint - (room + offset(state, entity, fan))


def status(state, entity):
    dev = _device(state, entity)
    return _status(dev) if dev else "collecting"


def residual(state, entity, setpoint, room, fan):
    """Correction to the base room prediction, 0 unless validated.

    In K over one finished MPC quarter (900–960 s, as the base model learns),
    not normalised to an hourly rate.
    """
    dev = _validated(state, entity)
    return _residual(dev, setpoint, room, fan) if dev else 0.0


def _validated(state, entity):
    dev = _device(state, entity)
    return dev if dev and _status(dev) == "validated" else None


def _residual(dev, setpoint, room, fan):
    # Never extrapolate a slope beyond the drives this device was trained on.
    # States restored from before the range was recorded wait for one quarter.
    if "range" not in dev:
        return 0.0
    best = _best(dev)
    e = _clip(setpoint - (room + (_offset(dev, fan) or 0.0)), *dev["range"])
    return _predict(dev["fits"][best], _hinge(e, THETAS[best]))


def threshold(state, entity):
    """Learned drive in K at which the unit starts to heat, None unless validated."""
    dev = _validated(state, entity)
    return THETAS[_best(dev)] if dev else None


def wrap(state, predict):
    """Add validated residuals to a room predictor for the planner.

    Returns ``predict`` itself when no device is validated, so plans stay
    identical. Corrections apply only to heads heating before and during the
    quarter, as learned, and average over heads sharing one room sensor.
    """
    devices = {
        entity: dev
        for entity in (state if isinstance(state, dict) else ())
        if (dev := _validated(state, entity))
    }
    if not devices:
        return predict

    def predictor(model, frame, actions):
        result = predict(model, frame, actions)
        if not result:
            return result
        try:
            return _corrected(result, frame, actions)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            # A learned correction must never cost the base forecast.
            return result

    def _corrected(result, frame, actions):
        probes = {}
        for u, a in zip(frame["units"], actions, strict=True):
            dev = devices.get(u["entity"])
            heating = dev and u["mode"] == a["mode"] == "heat"
            change = (
                _residual(dev, a["setpoint_c"], u["room_c"], a["fan"])
                if heating
                else 0.0
            )
            probes.setdefault(u.get("temperature") or u["entity"], []).append(change)
        rooms = [
            t + sum(changes) / len(changes)
            for t, u in zip(result["rooms_c"], frame["units"], strict=True)
            for changes in (probes[u.get("temperature") or u["entity"]],)
        ]
        return {**result, "rooms_c": rooms}

    return predictor


def _snap(value, low, high, step, origin, below=False):
    """First grid setting at or above value (or strictly below), within range."""
    first = ceil((low - origin) / step - 1e-9)
    last = floor((high - origin) / step + 1e-9)
    if first > last:
        return None
    k = ceil((value - origin) / step - 1e-9) - below
    return round(origin + _clip(k, first, last) * step, 4)


def targets(state, entity, room, fan, *, low, high, step, origin):
    """Response setpoints on the device grid, {} unless validated.

    ``hold``: the highest setting whose drive stays below the threshold.
    ``gentle``/``strong``: the lowest setting inside the trained drives whose
    learned residual reaches GENTLE_K or STRONG_K per quarter. Consumption
    comes first. If none does, ``gentle`` takes the lowest heating setting and
    ``strong`` the highest trained one. The device range only bounds from
    outside.
    """
    dev = _validated(state, entity)
    if not dev or not step or step <= 0 or low > high:
        return {}
    best = _best(dev)
    theta = THETAS[best]
    base = room + (_offset(dev, fan) or 0.0)
    hold = _snap(base + theta, low, high, step, origin, below=True)
    if hold is None:
        return {}
    out = {"hold": hold}
    if "range" not in dev:
        return out
    # Grid settings strictly above the threshold, up to the trained drives.
    first = max(
        ceil((base + theta - origin) / step + 1e-9), ceil((low - origin) / step - 1e-9)
    )
    last = min(
        floor((base + dev["range"][1] - origin) / step + 1e-9),
        floor((high - origin) / step + 1e-9),
    )
    grid = [round(origin + k * step, 4) for k in range(first, last + 1)]
    for name, rate in (("gentle", GENTLE_K), ("strong", STRONG_K)):
        enough = [g for g in grid if _residual(dev, g, room, fan) >= rate]
        if enough:
            out[name] = enough[0]
        elif grid:
            out[name] = grid[0] if name == "gentle" else grid[-1]
    return out


def ceiling(state, entity, room, fan):
    """Highest setpoint inside the trained drives, None unless validated."""
    dev = _validated(state, entity)
    if not dev or "range" not in dev:
        return None
    return room + (_offset(dev, fan) or 0.0) + dev["range"][1]


def summary(state, entity):
    """Compact diagnostics for one device."""
    dev = _device(state, entity)
    if not dev:
        return {"status": "collecting", "pairs": 0, "offset_by_fan": {}}
    totals = dev["totals"]
    best = _best(dev)
    out = {
        "status": _status(dev),
        "pairs": totals["n"],
        "offset_by_fan": {
            str(int(k) * 10): [round(v[1], 2), v[0]]
            for k, v in sorted(dev["offsets"].items(), key=lambda kv: int(kv[0]))
            if v[0] >= PROVEN
        },
    }
    if "activity" in dev:
        out["activity"] = {k: round(v, 2) for k, v in dev["activity"].items()}
    if best is not None and totals["weight"] >= 1:
        c, a, b = dev["fits"][best]["w"]
        out.update(
            theta=THETAS[best],
            c=round(c, 4),
            a=round(a, 4),
            b=round(b, 4),
            **{
                f"{key}_error_k": round(totals[key] / totals["weight"], 4)
                for key in ("base", "corrected", "line")
            },
        )
    return out
