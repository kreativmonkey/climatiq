"""Per-device response of an indoor unit to its setpoint, with no I/O.

Many heads regulate on their own return-air probe, which can read well above
the room at low fan. They deliver heat only once the setpoint clears that
probe by some margin. Nothing here assumes such behaviour. For each device it
learns the probe offset per fan bin, then tests a grid of thresholds on the
base MPC model's residuals. A threshold counts only after its pre-update
predictions beat the base model on held-out quarters. Until then every public
estimate is neutral. Linear devices with an accurate base model stay neutral.

State: ``{entity: device}``, JSON-serialisable.
"""

from math import isfinite, sqrt

SCHEMA = 1
THETAS = tuple(i / 4 for i in range(13))
WINDOW = 96
MIN_PAIRS = 32
MIN_SIDE = 8
RATIO = 0.9
RIDGE = 24.0
FORGETTING = 0.999
PROVEN = 24
STABLE_S = 1800
HEAD_FRESH_S = 900
MAX_RESIDUAL = 0.65


def _number(x, lo, hi):
    return type(x) in (float, int) and isfinite(x) and lo <= x <= hi


def _clip(x, lo, hi):
    return min(hi, max(x, lo))


def _new(source):
    p = 1 / RIDGE
    return {
        "schema": SCHEMA,
        "source": source,
        "offsets": {},
        # a, b and the symmetric 2x2 covariance (p00, p01, p11) per threshold.
        "fits": [[0.0, 0.0, p, 0.0, p] for _ in THETAS],
        # [drive, |base error|, |corrected error|, squared error per threshold]
        "recent": [],
    }


def _valid_device(dev):
    if not isinstance(dev, dict) or dev.get("schema") != SCHEMA:
        return False
    source = dev.get("source")
    offsets, fits, recent = dev.get("offsets"), dev.get("fits"), dev.get("recent")
    run = dev.get("run")
    return (
        (source is None or (isinstance(source, str) and len(source) <= 256))
        and isinstance(offsets, dict)
        and all(
            k in {str(i) for i in range(11)}
            and isinstance(v, list)
            and len(v) == 2
            and type(v[0]) is int
            and 0 < v[0] <= 10**6
            and _number(v[1], -10, 10)
            for k, v in offsets.items()
        )
        and isinstance(fits, list)
        and len(fits) == len(THETAS)
        and all(
            isinstance(f, list)
            and len(f) == 5
            and _number(f[0], -5, 5)
            and _number(f[1], -5, 5)
            and _number(f[2], 1e-12, 1 / RIDGE)
            and _number(f[4], 1e-12, 1 / RIDGE)
            and _number(f[3], -1, 1)
            and f[3] ** 2 <= f[2] * f[4] * (1 + 1e-9)
            for f in fits
        )
        and isinstance(recent, list)
        and len(recent) <= WINDOW
        and all(
            isinstance(row, list)
            and len(row) == 3 + len(THETAS)
            and _number(row[0], -20, 20)
            and all(_number(v, 0, 100) for v in row[1:])
            for row in recent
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
    count = min(count + 1, 10**6)
    mean += (sample - mean) / min(count, 256)
    dev["offsets"][str(_bin(fan))] = [count, round(mean, 6)]


def _features(e, theta):
    return min(e - theta, 0.0), max(e - theta, 0.0)


def _rls(fit, x, target):
    a, b, p00, p01, p11 = fit
    px = (p00 * x[0] + p01 * x[1], p01 * x[0] + p11 * x[1])
    gain = [v / (FORGETTING + px[0] * x[0] + px[1] * x[1]) for v in px]
    error = target - a * x[0] - b * x[1]
    a, b = a + gain[0] * error, b + gain[1] * error
    p00 = (p00 - gain[0] * px[0]) / FORGETTING
    p01 = (p01 - gain[0] * px[1]) / FORGETTING
    p11 = (p11 - gain[1] * px[1]) / FORGETTING
    # Bound uncertainty at the prior. Scaling both axes keeps it positive definite.
    s0 = min(1.0, sqrt(1 / (RIDGE * p00))) if p00 > 0 else 1.0
    s1 = min(1.0, sqrt(1 / (RIDGE * p11))) if p11 > 0 else 1.0
    p00 = _clip(p00 * s0 * s0, 1e-12, 1 / RIDGE)
    p11 = _clip(p11 * s1 * s1, 1e-12, 1 / RIDGE)
    p01 = _clip(p01 * s0 * s1, -sqrt(p00 * p11), sqrt(p00 * p11))
    fit[:] = [_clip(a, -5, 5), _clip(b, -5, 5), p00, p01, p11]


def _best(dev):
    recent = dev["recent"]
    if not recent:
        return None
    sums = [sum(row[3 + i] for row in recent) for i in range(len(THETAS))]
    return min(range(len(THETAS)), key=lambda i: (sums[i], i))


def _estimate(dev, index, e):
    a, b = dev["fits"][index][:2]
    x = _features(e, THETAS[index])
    return _clip(a * x[0] + b * x[1], -MAX_RESIDUAL, MAX_RESIDUAL)


def _train(dev, e, target):
    best = _best(dev)
    # Score every candidate with its prediction made before this update.
    estimates = [_estimate(dev, i, e) for i in range(len(THETAS))]
    corrected = target - (estimates[best] if best is not None else 0.0)
    row = [e, abs(target), abs(corrected), *((target - v) ** 2 for v in estimates)]
    for fit, theta in zip(dev["fits"], THETAS, strict=True):
        _rls(fit, _features(e, theta), target)
    dev["recent"] = [*dev["recent"][-(WINDOW - 1) :], [round(v, 5) for v in row]]


def _status(dev):
    recent = dev["recent"]
    best = _best(dev)
    if len(recent) < MIN_PAIRS or best is None:
        return "collecting"
    theta = THETAS[best]
    if (
        min(
            sum(row[0] < theta for row in recent), sum(row[0] > theta for row in recent)
        )
        < MIN_SIDE
    ):
        return "collecting"
    base = sum(row[1] for row in recent)
    corrected = sum(row[2] for row in recent)
    return "validated" if base > 0 and corrected <= RATIO * base else "rejected"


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
        room = o["room_c"]
        head = o.get("head_c")
        if (
            start - since >= STABLE_S
            and _number(head, -20, 60)
            and _number(o.get("head_ts"), start - HEAD_FRESH_S, start)
        ):
            _learn_offset(dev, a["fan"], head - room)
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
    """Correction in K per quarter to the base room prediction. 0 unless validated."""
    dev = _device(state, entity)
    if not dev or _status(dev) != "validated":
        return 0.0
    return _estimate(dev, _best(dev), drive(state, entity, setpoint, room, fan))


def summary(state, entity):
    """Compact diagnostics for one device."""
    dev = _device(state, entity)
    if not dev:
        return {"status": "collecting", "pairs": 0, "offset_by_fan": {}}
    recent = dev["recent"]
    best = _best(dev)
    out = {
        "status": _status(dev),
        "pairs": len(recent),
        "offset_by_fan": {
            str(int(k) * 10): [round(v[1], 2), v[0]]
            for k, v in sorted(dev["offsets"].items(), key=lambda kv: int(kv[0]))
            if v[0] >= PROVEN
        },
    }
    if best is not None:
        a, b = dev["fits"][best][:2]
        out.update(
            theta=THETAS[best],
            a=round(a, 4),
            b=round(b, 4),
            base_error_k=round(sum(r[1] for r in recent) / len(recent), 4),
            corrected_error_k=round(sum(r[2] for r in recent) / len(recent), 4),
        )
    return out
