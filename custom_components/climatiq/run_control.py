"""Feeds the learned waiting/running model of one head and plans with it."""

from collections import deque
import logging
from statistics import median

from .core import mpc_policy, run_response

_LOGGER = logging.getLogger(__name__)

# Quarters ahead at which both models are compared.
AHEAD = 8
# A single meter spike is no start: judge the median of the last ten minutes.
WINDOW_S = 600
# An earlier clock must last this long before later quarters are dropped.
REWIND_S = 3600
# How long a price-driven raise belongs to the joint planner, as there.
PREHEAT_S = 7200
# Recorded quarters are refitted less often than live ones, to save time.
REFIT = 16


def _roll(predict, model, frame, setpoints):
    """The joint planner's room forecast for the only heating head."""
    index = next(i for i, u in enumerate(frame["units"]) if u["mode"] == "heat")
    for setpoint in setpoints:
        units = list(frame["units"])
        units[index] = {**units[index], "setpoint_c": setpoint}
        result = predict(model, frame, units)
        units = [
            {
                **u,
                "room_c": t,
                "trend": t - u["room_c"],
                # As in the planner: one ventilation impulse, ageing fan level.
                "air_k_h": 0,
                "fan_quarters": None
                if u.get("fan_quarters") is None
                else u["fan_quarters"] + 1,
            }
            for u, t in zip(units, result["rooms_c"], strict=True)
        ]
        frame = {**frame, "units": units, "power_w": result["power_w"]}
    return frame["units"][index]["room_c"]


def _learn(rows, origin, joint, predict, model):
    """Runs in an executor: refit without a model, compare old forecasts."""
    errors = None
    if origin:
        frame, learned, start = origin
        recent = rows[-AHEAD - 1 :]
        if len(recent) == AHEAD + 1 and len(run_response.pairs(recent)) == AHEAD:
            setpoints = [r[3] for r in recent[:-1]]
            actual = recent[-1][1]
            ahead = run_response.forecast(learned, start, setpoints)[-1]["room_c"]
            base = _roll(predict, joint, frame, setpoints)
            errors = abs(ahead - actual), abs(base - actual)
    return run_response.fit(rows) if model is None else model, errors


def _replay(rows, frame_at, joint, predict):
    """Runs in an executor: judge recorded quarters as if they were live.

    Each forecast uses only the quarters before it. The joint model has already
    learned from this period, so the comparison favours it, never the new model.
    """
    record, model, origins = {}, None, deque(maxlen=AHEAD)
    for end in range(1, len(rows) + 1):
        past = rows[:end]
        ts = past[-1][0]
        if end % REFIT == 0:
            model = run_response.fit(past)
        origin = origins[0] if len(origins) == AHEAD else None
        _, errors = _learn(past, origin, joint, predict, model or False)
        if errors:
            run_response.score(record, *errors, ts)
        frame = frame_at(ts) if model else None
        origins.append(
            (frame, model, run_response.start(model, past)) if frame else None
        )
    return record


class RunControl:
    def __init__(self):
        self.state = {}
        # Volatile: fitted models with the quarter they were made in, recent
        # power readings and the origins of forecasts still to be compared.
        self.models, self.power = {}, deque()
        self.origins, self.owner = deque(maxlen=AHEAD), None
        self.rewound, self.preheats = None, {}

    @staticmethod
    def head(frame):
        """The only heating head. The meter cannot tell several apart."""
        heating = [i for i, u in enumerate(frame["units"]) if u["mode"] == "heat"]
        return heating[0] if len(heating) == 1 else None

    async def observe(self, run, frame, joint, predict):
        """Take one reading. A finished quarter teaches and is scored.

        ``run`` executes a function off the event loop. ``predict`` is the
        joint planner's own room forecast, the standard to keep up with.
        """
        ts, index = frame["ts"], self.head(frame)
        if index is None:
            self.owner = None
            return
        if not frame["power_fresh"] or frame["power_w"] is None:
            # A short gap only delays the quarter. A long one splits the rows,
            # and split quarters are never compared.
            return
        unit = frame["units"][index]
        entity = unit["entity"]
        if entity != self.owner or (self.power and self.power[-1][0] > ts):
            self.power.clear()
            self.origins.clear()
            self.owner = entity
        rows = self.state.get(entity, {}).get("rows")
        if rows and rows[-1][0] > ts:
            # Wrong clock readings must not erase what was learned. Only an
            # earlier clock that runs on steadily for an hour is accepted.
            since, last = self.rewound or (ts, ts)
            if not 0 <= ts - last <= run_response.QUARTER + run_response.SLACK:
                since = ts
            self.rewound = since, ts
            if ts - since < REWIND_S:
                return
        self.rewound = None
        self.power.append((ts, frame["power_w"]))
        while self.power[0][0] < ts - WINDOW_S:
            self.power.popleft()
        if not run_response.observe(
            self.state,
            entity,
            unit["temperature"],
            {
                "ts": ts,
                "room_c": unit["room_c"],
                "trend": unit["trend"],
                "setpoint_c": unit["setpoint_c"],
                "head_c": unit["head_c"],
                "power_w": median(w for _, w in self.power),
                "outdoor_c": frame["outdoor_c"],
            },
        ):
            return
        record = self.state[entity]
        rows = [list(r) for r in record["rows"]]
        model, age = self.models.get(entity, (None, 0))
        origin = self.origins[0] if len(self.origins) == AHEAD else None
        # Once an hour is often enough for quarter-hour evidence.
        keep = model if age % 4 else None
        model, errors = await run(_learn, rows, origin, joint, predict, keep)
        self.models[entity] = model, age + 1
        if errors:
            run_response.score(record["score"], *errors, ts)
        start = run_response.start(model, rows) if model else None
        plain = {**frame, "units": [dict(u) for u in frame["units"]]}
        self.origins.append((plain, model, start) if model else None)

    async def seed(self, run, entity, source, readings, frame_at, joint, predict):
        """Put recorded quarters before the live ones, once per room sensor.

        Returns the number of quarters added. Live quarters always win. Without
        a trained joint model there is no fair comparison, so only rows are kept.
        """
        past = {}
        for reading in readings:
            run_response.observe(past, entity, source, reading)
        past = past.get(entity, {}).get("rows", [])

        def merged():
            record = self.state.get(entity)
            if record is None or record.get("source") != source:
                live, record = [], None
            else:
                live = record["rows"]
            first = live[0][0] if live else float("inf")
            old = [r for r in past if r[0] + run_response.QUARTER <= first]
            room = run_response.MAX_ROWS - len(live)
            return record, old[-room:] if room > 0 else [], live

        record, old, live = merged()
        if not old or (record or {}).get("seeded"):
            if record:
                record["seeded"] = True
            return 0
        score = {}
        if joint and joint.get("samples", 0) >= run_response.MIN_SCORED:
            rows = [list(r) for r in old + live]
            score = await run(_replay, rows, frame_at, joint, predict)
        # Quarters may have finished meanwhile.
        record, old, live = merged()
        if record is None:
            record = self.state[entity] = {
                "schema": run_response.SCHEMA,
                "source": source,
                "rows": [],
                "score": {},
            }
        record["rows"][:0] = old
        record["seeded"] = True
        if score.get("n", 0) > record["score"].get("n", 0):
            record["score"] = score
        # Fit again with the next quarter.
        self.models.pop(entity, None)
        return len(old)

    def _ready(self, entity, now):
        model = self.models.get(entity, (None, 0))[0]
        record = self.state.get(entity)
        if (
            model
            and record
            and record["rows"]
            # Never act on a remembered state, e.g. after the probe is lost.
            and 0
            <= now - record["rows"][-1][0]
            <= run_response.QUARTER + run_response.SLACK
            and run_response.proven(record["score"], now)
        ):
            return model
        return None

    async def improve(self, run, frame, plan, window, export):
        """The plan with this head's own setpoint path, or the plan itself."""
        index = self.head(frame)
        if index is None or not frame["power_fresh"]:
            return plan
        unit = frame["units"][index]
        model = self._ready(unit["entity"], frame["ts"])
        # Fan, mode and other heads stay with the joint planner.
        if (
            model is None
            or not unit.get("adjustable")
            or unit.get("head_c") is None
            # Heating up for a return is planned over many hours.
            or unit.get("return_band")
            or plan["index"] not in (None, index)
            or not set(plan["change"]) <= {"setpoint_c"}
        ):
            return plan
        current, step = unit["setpoint_c"], unit["step_c"]
        room = unit["room_c"]
        # So is storing cheap heat above the target.
        if window and not window[0].get("flat") and room >= unit["target_c"]:
            if plan["change"].get("setpoint_c", current) > current:
                self.preheats[unit["entity"]] = frame["ts"]
            since = frame["ts"] - self.preheats.get(unit["entity"], float("-inf"))
            if 0 <= since < PREHEAT_S:
                return plan
        if "preheat_price" in unit:
            return plan
        low, high = max(16, unit["device_min_c"]), min(30, unit["device_max_c"])
        # The trained range limits raises only. Lowering must stay possible.
        top = high if unit["raise_to_c"] is None else min(high, unit["raise_to_c"])
        limit = unit["lower_above_c"]
        grid = [
            current + k * step
            for k in ((-2, -1, 1, 2) if step <= 0.5 else (-1, 1))
            if low <= current + k * step <= (top if k > 0 else high)
            and (room >= unit["min_c"] if k < 0 else room <= unit["max_c"])
            # Each step down must start above the limit, not just the first.
            and (k > 0 or limit is None or current + (k + 1) * step > limit)
        ]
        rows = self.state[unit["entity"]]["rows"]
        origin = {
            **run_response.start(model, rows),
            "room_c": room,
            "trend": unit["trend"],
            "outdoor_c": frame["outdoor_c"],
        }
        slots = window[: run_response.HORIZON]
        nominal = {"price": mpc_policy.NOMINAL_EUR_KWH, "solar_kw": 0}
        slots += [nominal] * (run_response.HORIZON - len(slots))

        def tariff(quarter, kilowatts):
            return mpc_policy.effective_price(slots[quarter], export, 1000 * kilowatts)

        targets = [
            mpc_policy.target_at(unit, frame["ts"] + run_response.QUARTER * k)
            for k in range(1, run_response.HORIZON + 1)
        ]
        chosen = await run(
            run_response.plan, model, origin, unit, current, grid, tariff, targets
        )
        path = run_response.forecast(model, origin, [chosen] * len(plan["power_w"]))
        shared = [
            i
            for i, u in enumerate(frame["units"])
            if u["temperature"] == unit["temperature"]
        ]
        return self._merge(plan, index, unit, chosen, path, shared)

    @staticmethod
    def _merge(plan, index, unit, chosen, path, shared):
        current = unit["setpoint_c"]
        change = {} if chosen == current else {"setpoint_c": chosen}
        if change and change not in unit["options"]:
            unit["options"].append(change)
        nothing = {"index": None, "change": {}}
        steps = [nothing if s["index"] == index else s for s in plan["steps"]]
        steps[0] = {"index": index, "change": change} if change else nothing
        # Published endpoints: eight quarters, then one per hour.
        ends = [*range(AHEAD), *range(AHEAD + 3, len(path), 4)]
        rooms = [list(r) for r in plan["rooms_c"]]
        for row, quarter in zip(rooms, ends, strict=True):
            for i in shared:
                row[i] = path[quarter]["room_c"]
        watts = [1000 * p["power_kw"] for p in path]
        merged = {
            **plan,
            "index": index if change else None,
            "change": change,
            "reason": "hold"
            if not change
            else "more_heat"
            if chosen > current
            else "less_heat",
            "steps": steps,
            "rooms_c": rooms,
            "power_w": watts,
            "energy_kwh": sum(watts) / 4000,
            "basis": "run_response",
        }
        hours = plan.get("cost_horizon_h")
        if hours:
            before, after = sum(plan["power_w"][: hours * 4]), sum(watts[: hours * 4])
            # Same tariff slots, scaled to the energy now expected in them.
            if before > 0:
                merged["cost_eur"] = plan["cost_eur"] * after / before
        return merged

    def summary(self, now):
        out = {}
        for entity, record in self.state.items():
            model = self.models.get(entity, (None, 0))[0]
            score = record["score"]
            out[entity] = {
                "status": "collecting"
                if model is None
                else "active"
                if run_response.proven(score, now)
                else "observing",
                "quarters": len(record["rows"]),
                "compared": score.get("n", 0),
                **(
                    {"error_ratio": round(score["learned"] / score["base"], 3)}
                    if score.get("base")
                    else {}
                ),
                **(
                    {
                        "starts": model["starts"],
                        "running_above_w": round(model["level_w"]),
                        "start_chance": {
                            str(d): round(
                                run_response.start_probability(model, d, 2), 2
                            )
                            for d in (0, 1, 2, 3)
                        },
                    }
                    if model
                    else {}
                ),
            }
        return out
