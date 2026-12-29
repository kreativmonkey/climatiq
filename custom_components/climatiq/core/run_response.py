"""When one head starts, keeps running and stops, learned with no I/O.

Many heads answer a raised setpoint late and at random, then keep running well
below the setting that started them. A model that expects an immediate, linear
effect keeps raising and overshoots. This module learns from finished quarters:

* two meter levels, waiting and running, if the meter shows them at all;
* how likely a start is for the demand (setpoint above the head's own reading)
  and the time spent waiting, and how likely a stop is;
* the room change while waiting and while running, and the power it takes.

Nothing assumes such behaviour. Without two levels, or without enough starts
and stops, there is no model. A model may control only after its forecasts
beat the joint MPC model on this very device (``proven``).

State: ``{entity: {"schema", "source", "rows", "score"}}``, JSON-serialisable.
"""

from bisect import bisect_right
from math import exp, isfinite, log

SCHEMA = 1
QUARTER = 900
SLACK = 90
MAX_ROWS = 960
MIN_ROWS = 96
MIN_EVENTS = 4
# About 230 quarters, two to three days of operation, dominate each fit.
FORGETTING = 0.997
RIDGE = 0.3
HORIZON = 12
# Proof: decayed two-hour errors against the joint model.
SCORE_DECAY = 1 - 1 / 96
MIN_SCORED = 96
# Control starts at equal errors and ends only at a clear loss, so that it
# cannot flap between two planners.
ENTER, LEAVE = 1.0, 1.15
# A proof needs recent comparisons. Long enough to survive a restart.
PROOF_S = 12 * 3600
# Without comparisons, half of the evidence is gone after three days.
FADE_S = 3 * 86400
SYMMETRY = 3.2
MOVE_COST = 0.08
LIMITS = ((0, 1e11), (-20, 60), (-3, 3), (5, 40), (-10, 10), (0, 5e4), (-60, 60))


def _clip(x, lo, hi):
    return min(hi, max(x, lo))


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def _number(x, lo, hi):
    return type(x) in (float, int) and isfinite(x) and lo <= x <= hi


def _sigmoid(z):
    return 1 / (1 + exp(-_clip(z, -30, 30)))


def _valid_row(row):
    return (
        isinstance(row, list)
        and len(row) == len(LIMITS)
        and all(_number(v, *limit) for v, limit in zip(row, LIMITS, strict=True))
    )


def _valid(dev):
    if not isinstance(dev, dict) or dev.get("schema") != SCHEMA:
        return False
    rows, score = dev.get("rows"), dev.get("score")
    return (
        (dev.get("source") is None or isinstance(dev["source"], str))
        and isinstance(rows, list)
        and len(rows) <= MAX_ROWS
        and all(_valid_row(r) for r in rows)
        and all(a[0] < b[0] for a, b in zip(rows, rows[1:]))
        and isinstance(score, dict)
        and (
            not score
            or (
                set(score) == {"n", "learned", "base", "active", "at"}
                and type(score["n"]) is int
                and type(score["active"]) is bool
                and all(_number(score[k], 0, 1e6) for k in ("n", "learned", "base"))
                and _number(score["at"], 0, 1e11)
            )
        )
    )


def restore(state):
    """Keep valid device records of a stored state, drop the rest."""
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if isinstance(k, str) and _valid(v)}


def observe(state, entity, source, reading):
    """Record one reading. Returns True when it opened a new quarter.

    Within a quarter only the setpoint is taken over, up to half of it: a
    command follows the reading that caused it by seconds.
    """
    dev = state.get(entity)
    if dev is None or dev.get("source") != source:
        dev = state[entity] = {
            "schema": SCHEMA,
            "source": source,
            "rows": [],
            "score": {},
        }
    rows = dev["rows"]
    row = [
        reading["ts"],
        reading["room_c"],
        reading["trend"],
        reading["setpoint_c"],
        None if reading["head_c"] is None else reading["head_c"] - reading["room_c"],
        reading["power_w"],
        reading["outdoor_c"],
    ]
    if not _valid_row(row):
        return False
    # Quarters from the future are left over from a clock set back since. The
    # caller makes sure that the earlier time is no passing error.
    while rows and rows[-1][0] > row[0]:
        rows.pop()
    if rows and row[0] < rows[-1][0] + QUARTER:
        if 0 < row[0] - rows[-1][0] <= QUARTER / 2:
            rows[-1][3] = row[3]
        return False
    rows.append(row)
    del rows[:-MAX_ROWS]
    return True


def pairs(rows):
    """Indices of quarters followed directly by the next one."""
    return [
        i
        for i, (a, b) in enumerate(zip(rows, rows[1:]))
        if b[0] - a[0] <= QUARTER + SLACK
    ]


def running_level(rows):
    """Power that separates waiting from running, None without two levels.

    The waiting level is the lowest common power. Going up from it, the first
    empty stretch of the power distribution ends it.
    """
    values = sorted(log(max(r[5], 1)) for r in rows)
    if len(values) < MIN_ROWS:
        return None

    def share(low, high):
        return (bisect_right(values, high) - bisect_right(values, low)) / len(values)

    width = 0.12
    steps = 80
    start = values[len(values) // 50]
    grid = [start - width + i * 0.03 for i in range(steps)]
    density = [share(x, x + width) for x in grid]
    peak = next(
        (
            i
            for i in range(1, steps - 1)
            if density[i] >= 0.1
            and density[i] == max(density[i : i + 5])
            and density[i] >= density[i - 1]
        ),
        None,
    )
    if peak is None:
        return None
    for i in range(peak + 1, steps):
        if density[i] <= 0.25 * density[peak]:
            level = grid[i] + width / 2
            above = 1 - share(values[0] - 1, level)
            return exp(level) if above >= 0.05 else None
    return None


def _solve(matrix, vector):
    n = len(vector)
    m = [[*row, v] for row, v in zip(matrix, vector, strict=True)]
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(m[k][i]))
        m[i], m[p] = m[p], m[i]
        for k in range(i + 1, n):
            q = m[k][i] / m[i][i]
            for j in range(i, n + 1):
                m[k][j] -= q * m[i][j]
    out = [0.0] * n
    for i in reversed(range(n)):
        rest = sum(m[i][j] * out[j] for j in range(i + 1, n))
        out[i] = (m[i][n] - rest) / m[i][i]
    return out


def _least_squares(data):
    n = len(data[0][0])
    a = [[RIDGE * (i == j) for j in range(n)] for i in range(n)]
    b = [0.0] * n
    for x, y, w in data:
        for i in range(n):
            b[i] += w * x[i] * y
            for j in range(n):
                a[i][j] += w * x[i] * x[j]
    return _solve(a, b)


def _logistic(data):
    n = len(data[0][0])
    beta = [0.0] * n
    for _ in range(15):
        a = [[1.0 * (i == j) for j in range(n)] for i in range(n)]
        g = [-v for v in beta]
        for x, y, w in data:
            p = _sigmoid(_dot(beta, x))
            for i in range(n):
                g[i] += w * x[i] * (y - p)
                for j in range(n):
                    a[i][j] += w * p * (1 - p) * x[i] * x[j]
        step = _solve(a, g)
        beta = [v + _clip(s, -2, 2) for v, s in zip(beta, step, strict=True)]
        if max(map(abs, step)) < 1e-4:
            break
    return beta


def _start_x(demand, idle):
    return [1.0, demand, max(demand - 1, 0.0), min(idle, 12) / 4]


def _room_x(room, trend, kilowatts, outdoor):
    return [1.0, room - 22, 3 * trend, kilowatts, (outdoor - 8) / 10]


def _smoothed(rows):
    """The probe offset moves slowly but reads in half degrees."""
    out, value = [], None
    for row in rows:
        value = row[4] if value is None else value + 0.4 * (row[4] - value)
        out.append(value)
    return out


def _idle(rows, level):
    out, count = [], 0
    for i, row in enumerate(rows):
        if i and row[0] - rows[i - 1][0] > QUARTER + SLACK:
            count = 0
        count = 0 if row[5] > level else count + 1
        out.append(count)
    return out


def fit(rows):
    """Learn from the stored quarters, None without enough evidence."""
    level = running_level(rows)
    if level is None:
        return None
    offsets, idle = _smoothed(rows), _idle(rows, level)
    waiting = [r[5] / 1000 for r in rows if r[5] <= level]
    rest = sum(waiting) / len(waiting)
    starts, stops, power, first = [], [], [], []
    room = {False: [], True: []}
    for i in pairs(rows):
        a, b = rows[i], rows[i + 1]
        weight = FORGETTING ** (len(rows) - 2 - i)
        demand = a[3] - a[1] - offsets[i]
        was, now = a[5] > level, b[5] > level
        watts = (a[5] + b[5]) / 2000 if now else rest
        room[now].append((_room_x(a[1], a[2], watts, a[6]), b[1] - a[1], weight))
        if was:
            stops.append(([1.0, demand], float(not now), weight))
            if now:
                x = [1.0, a[5] / 1000, demand, 3 * a[2]]
                power.append((x, b[5] / 1000, weight))
        else:
            starts.append((_start_x(demand, idle[i]), float(now), weight))
            if now:
                first.append(([1.0, demand], b[5] / 1000, weight))
    if (
        len(room[False]) + len(room[True]) < MIN_ROWS
        or len(first) < MIN_EVENTS
        or sum(y for _, y, _ in stops) < MIN_EVENTS
        or not power
        or not room[False]
    ):
        return None
    running = [r[5] / 1000 for r in rows if r[5] > level]
    return {
        "level_w": level,
        "rest_kw": rest,
        "range_kw": (min(running), max(running)),
        "start": _logistic(starts),
        "stop": _logistic(stops),
        "power": _least_squares(power),
        "first": _least_squares(first),
        "room": {k: _least_squares(v) for k, v in room.items()},
        "starts": len(first),
    }


def start_probability(model, demand, idle):
    """Chance that a waiting head starts within the next quarter."""
    return _sigmoid(_dot(model["start"], _start_x(demand, idle)))


def stop_probability(model, demand):
    return _sigmoid(_dot(model["stop"], [1.0, demand]))


def start(model, rows):
    """The latest measured situation, as the origin of a forecast."""
    row = rows[-1]
    # Smoothing and idle time look back a few hours at most.
    recent = rows[-24:]
    on = row[5] > model["level_w"]
    return {
        "room_c": row[1],
        "trend": row[2],
        "on": on,
        "idle": _idle(recent, model["level_w"])[-1],
        "power_kw": row[5] / 1000,
        "offset_k": _smoothed(recent)[-1],
        "outdoor_c": row[6],
    }


def _branches(origin):
    """Waiting branch and running branch, each with its probability."""
    on = float(origin["on"])
    room, trend = origin["room_c"], _clip(origin["trend"], -0.6, 0.8)
    return (1 - on, room, trend, origin["idle"], on, room, trend, origin["power_kw"])


def _step(model, state, setpoint, offset, outdoor):
    p0, t0, r0, idle, p1, t1, r1, kw = state
    d0, d1 = setpoint - t0 - offset, setpoint - t1 - offset
    begin = p0 * start_probability(model, d0, idle)
    end = p1 * stop_probability(model, d1)
    stay, keep = p0 - begin, p1 - end
    low, high = model["range_kw"]
    kept = _clip(_dot(model["power"], [1.0, kw, d1, 3 * r1]), low, high)
    fresh = _clip(_dot(model["first"], [1.0, d0]), low, high)
    rest = model["rest_kw"]

    def change(on, room, trend, watts):
        x = _room_x(room, trend, watts, outdoor)
        return _clip(_dot(model["room"][on], x), -0.6, 0.8)

    a, b = change(False, t0, r0, rest), change(False, t1, r1, rest)
    c = change(True, t1, r1, (kw + kept) / 2)
    d = change(True, t0, r0, (rest + fresh) / 2)
    q0, q1 = max(stay + end, 1e-9), max(keep + begin, 1e-9)
    return (
        q0,
        (stay * (t0 + a) + end * (t1 + b)) / q0,
        (stay * a + end * b) / q0,
        stay * (idle + 1) / q0,
        q1,
        (keep * (t1 + c) + begin * (t0 + d)) / q1,
        (keep * c + begin * d) / q1,
        (keep * kept + begin * fresh) / q1,
    )


def forecast(model, origin, setpoints):
    """Expected room temperature and power for each following quarter."""
    state, out = _branches(origin), []
    for setpoint in setpoints:
        state = _step(model, state, setpoint, origin["offset_k"], origin["outdoor_c"])
        p0, t0, _, _, p1, t1, _, kw = state
        out.append(
            {
                "room_c": p0 * t0 + p1 * t1,
                "power_kw": p0 * model["rest_kw"] + p1 * kw,
                "running": p1,
            }
        )
    return out


def _discomfort(room, unit, target):
    low, high = unit["min_c"], unit["max_c"]
    cold, hot = max(0.0, low + 0.05 - room), max(0.0, room - high + 0.05)
    return (
        SYMMETRY * (_clip(room, low, high) - target) ** 2
        + 8 * cold
        + 4 * cold**2
        + 4 * hot
        + 2 * hot**2
    )


def plan(model, origin, unit, current, grid, tariff, targets=None):
    """Setpoint for the next quarter: now one setting, later at most one more.

    Weighs the distance from the target and the energy of the waiting and the
    running branch by their probabilities. ``tariff(quarter, kilowatts)`` is
    the price per kWh at that load, ``targets`` the target of each quarter.
    """
    targets = targets or [unit["target_c"]] * HORIZON
    offset, outdoor = origin["offset_k"], origin["outdoor_c"]
    rest = model["rest_kw"]
    settings = sorted({current, *grid})

    def cost(state, quarter):
        p0, t0, _, _, p1, t1, _, kw = state
        target = targets[quarter]
        comfort = p0 * _discomfort(t0, unit, target)
        comfort += p1 * _discomfort(t1, unit, target)
        energy = p0 * rest * max(0, tariff(quarter, rest))
        energy += p1 * kw * max(0, tariff(quarter, kw))
        return 0.25 * (comfort + energy)

    best = (float("inf"), current)
    for first in sorted(settings, key=lambda s: abs(s - current)):
        state = _branches(origin)
        total = MOVE_COST * (first != current)
        for k in range(1, HORIZON + 1):
            state = _step(model, state, first, offset, outdoor)
            total += cost(state, k - 1)
            if total >= best[0]:
                break
            if k in (1, 2, 4):
                for second in settings:
                    if second == first:
                        continue
                    later, value = state, total + MOVE_COST
                    for quarter in range(k, HORIZON):
                        later = _step(model, later, second, offset, outdoor)
                        value += cost(later, quarter)
                        if value >= best[0]:
                            break
                    else:
                        best = (value, first)
        else:
            best = min(best, (total, first), key=lambda b: b[0])
    return best[1]


def score(record, learned, base, now):
    """Add one pair of absolute two-hour forecast errors."""
    pause = now - record.get("at", now)
    if not 0 <= pause <= PROOF_S:
        # An expired proof is earned again. Daily pauses, while other heads
        # heat, fade the evidence. A season or a wrong clock deletes it.
        keep = 0.5 ** (pause / FADE_S) if pause > 0 else 0.0
        record.update(
            n=int(record["n"] * keep),
            learned=record["learned"] * keep,
            base=record["base"] * keep,
            active=False,
        )
    record["at"] = now
    # More than the decayed totals remember would only outlive a pause.
    record["n"] = min(record.get("n", 0) + 1, 2 * MIN_SCORED)
    record["learned"] = SCORE_DECAY * record.get("learned", 0.0) + learned
    record["base"] = SCORE_DECAY * record.get("base", 0.0) + base
    limit = LEAVE if record.get("active") else ENTER
    record["active"] = (
        record["n"] >= MIN_SCORED and record["learned"] <= limit * record["base"]
    )


def proven(record, now):
    """Whether recent forecasts of this device keep up with the joint model's."""
    return record.get("active", False) and 0 <= now - record["at"] <= PROOF_S
