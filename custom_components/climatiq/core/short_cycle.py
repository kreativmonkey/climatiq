"""Learn at which setpoints an indoor unit makes the compressor short-cycle. No I/O.

A compressor has a minimum output. Below it, it starts and stops. The limit is
learned per indoor unit on its drive, the setpoint minus the unit's own reading,
because the unit regulates on that reading. Nothing assumes such a drive exists.
Without repeated evidence there is no zone and every step stays free.

State: ``{entity: {"at": time, "bins": {bin: evidence}}}``, JSON-serialisable.
One clean short cycle adds 1 to the bin of its drive. Uninterrupted running
subtracts, and all evidence halves every HALF_LIFE_S.
"""

from collections import deque
from math import isfinite

# Two bins per half-degree step, so neighbouring settings stay distinguishable.
BIN_K = 0.25
MAX_BIN = 40
# Three cycles must agree. The margin below 3 covers fading between them.
HOLD = 2.5
# About an hour of cycling. Bounds how long a wrong conclusion can last.
CAP = 6.0
HALF_LIFE_S = 14 * 86400
# In multiples of the configured short-cycle time (10 minutes by default).
PERIOD = 2  # stop to stop: at least three starts an hour
STEADY = 3  # uninterrupted running that offsets half a cycle
STEADY_WEIGHT = 0.5
# The unit's reading swings with the compressor. Its highest value in this time,
# longer than one cycle, compares cycling with steady running and keeps one low
# reading from releasing a step.
HEAD_S = 900
# With several units heating, the served one's reading follows the compressor.
# Others may move by at most this share of it.
MIN_SWING_K = 0.25
MAX_OTHER_SWING = 0.25
MAX_GAP_S = 180


def _number(x, lo, hi):
    return type(x) in (float, int) and isfinite(x) and lo <= x <= hi


def _valid(record, now):
    return (
        isinstance(record, dict)
        and set(record) == {"at", "bins"}
        # A record from the future would never fade.
        and _number(record["at"], 0, now + 86400)
        and isinstance(record["bins"], dict)
        and all(
            k in {str(i) for i in range(-MAX_BIN, MAX_BIN + 1)} and _number(v, 0, CAP)
            for k, v in record["bins"].items()
        )
    )


def _bin(drive):
    return max(-MAX_BIN, min(MAX_BIN, round(drive / BIN_K)))


def _evidence(bins, k):
    """Evidence at drives similar to bin k.

    It reaches further up: short runs warm the unit's reading less, so the real
    drive after a lower setpoint ends up above the one expected beforehand.
    """
    return sum(bins.get(i, 0) for i in range(k - 1, k + 3))


def _heating_heads(units):
    return {u["entity"]: u["head_c"] for u in units if u["mode"] == "heat"}


def _follower(before, start, stop):
    """The one unit whose reading fell in the pause and rose in the run."""
    if any(None in (before[e], start[e], stop[e]) for e in start):
        # A unit without a reading could be the served one.
        return None
    swings = sorted((min(before[e], stop[e]) - start[e], e) for e in start)
    if not swings or swings[-1][0] < MIN_SWING_K:
        return None
    if len(swings) > 1 and swings[-2][0] > MAX_OTHER_SWING * swings[-1][0]:
        return None
    return swings[-1][1]


def holds(unit, target):
    """Whether lowering to ``target`` would enter a learned short-cycling drive.

    The one rule for economic returns, MPC options and planned later steps.
    ``unit["cycling"]`` comes from ``CycleGuard.zone``. Raising the setpoint
    and correcting a room above its band always stay free.
    """
    cycling = unit.get("cycling")
    if not cycling or target >= unit["setpoint_c"] or unit["room_c"] > unit["max_c"]:
        return False
    drive = target - unit["room_c"] - cycling["offset_k"]
    return any(low <= drive < high for low, high in cycling["drives"])


class CycleGuard:
    def __init__(self):
        self.state = {}
        self._heads = {}
        self._at = None
        self._reset(None)

    def _reset(self, key):
        """Forget the current run. The next stop only anchors a new count."""
        self._key = key
        self._stop = None
        self._stop_heads = None
        self._run = None

    def restore(self, saved, entities, now):
        """Keep valid records of configured units, drop the rest."""
        saved = saved if isinstance(saved, dict) else {}
        self.state = {
            k: {"at": v["at"], "bins": dict(v["bins"])}
            for k, v in saved.items()
            if k in entities and _valid(v, now)
        }

    def _bins(self, entity, now):
        record = self.state.get(entity)
        if not record:
            return {}
        fade = 0.5 ** (max(0, now - record["at"]) / HALF_LIFE_S)
        return {int(k): v * fade for k, v in record["bins"].items()}

    def _store(self, entity, now, bins):
        bins = {str(k): round(v, 4) for k, v in sorted(bins.items()) if v >= 0.05}
        if bins:
            self.state[entity] = {"at": now, "bins": bins}
        else:
            self.state.pop(entity, None)

    def _head(self, entity, since):
        values = [v for at, v in self._heads.get(entity, ()) if at >= since]
        return max(values, default=None)

    def observe(self, now, units, *, compressor, defrost, short_s):
        """Learn from one observation of the whole outdoor unit.

        ``units``: entity, mode, setpoint_c, head_c and ``active``, the unit's
        own report whether it delivers output (None when unknown).
        """
        for u in units:
            heads = self._heads.setdefault(u["entity"], deque(maxlen=128))
            while heads and not now - HEAD_S <= heads[0][0] <= now:
                heads.popleft()
            if _number(u["head_c"], -20, 60):
                heads.append((now, u["head_c"]))
        gap = None if self._at is None else now - self._at
        self._at = now
        # Any changed mode or setpoint can start or stop the compressor.
        key = [(u["entity"], u["mode"], u["setpoint_c"]) for u in units]
        if (
            gap is None
            or not 0 <= gap <= MAX_GAP_S
            or key != self._key
            or compressor not in ("running", "idle")
            or defrost in ("possible", "active")
            or any(u["mode"] not in ("heat", "off") for u in units)
        ):
            self._reset(key)
            return
        if compressor == "running":
            self._running(now, units, short_s)
        elif self._run:
            run, stopped, before = self._run, self._stop, self._stop_heads
            heads = _heating_heads(units)
            self._run, self._stop, self._stop_heads = None, now, heads
            if (
                stopped is not None
                and now - run["since"] < short_s
                and now - stopped <= PERIOD * short_s
                and (owner := run["owner"] or _follower(before, run["heads"], heads))
            ):
                self._learn(owner, units, now, stopped, 1)

    def _running(self, now, units, short_s):
        run = self._run
        if run is None:
            run = self._run = {
                "since": now,
                "mark": now,
                "owner": None,
                "clear": True,
                "heads": _heating_heads(units),
            }
        heating = [u for u in units if u["mode"] == "heat"]
        # The meter covers the whole outdoor unit. With several units heating,
        # their activity reports may name the one being served. Many gateways
        # derive them from the mode, so a cycle falls back to the readings.
        # Steady running moves no reading: it is counter-evidence only when
        # the unit is named here. Otherwise evidence just fades.
        serving = heating if len(heating) == 1 else [u for u in heating if u["active"]]
        if (
            len(serving) > 1
            or (len(heating) != 1 and any(u["active"] is None for u in heating))
            or (serving and run["owner"] not in (None, serving[0]["entity"]))
            or any(u["head_c"] is None or u["setpoint_c"] is None for u in serving)
        ):
            run["clear"] = False
        run["owner"] = (
            None
            if not run["clear"]
            else serving[0]["entity"]
            if serving
            else run["owner"]
        )
        if now - run["mark"] >= STEADY * short_s > 0:
            if run["owner"]:
                self._learn(run["owner"], units, now, run["mark"], -STEADY_WEIGHT)
            run["mark"] = now

    def _learn(self, entity, units, now, since, weight):
        head = self._head(entity, max(since, now - HEAD_S))
        setpoint = next(u["setpoint_c"] for u in units if u["entity"] == entity)
        if head is None or setpoint is None:
            return
        k = _bin(setpoint - head)
        bins = self._bins(entity, now)
        if weight > 0:
            if _evidence(bins, k) + weight > CAP:
                return
            bins[k] = bins.get(k, 0) + weight
        else:
            # More drive asks for more output, so it would run steadily as well.
            bins = {i: v + weight if i >= k else v for i, v in bins.items()}
        self._store(entity, now, bins)

    def _zones(self, entity, now):
        """Drives to avoid as [low, high) in K, neighbouring bins merged."""
        bins = self._bins(entity, now)
        zones = []
        for k in range(-MAX_BIN, MAX_BIN + 1) if bins else ():
            if _evidence(bins, k) < HOLD:
                continue
            low, high = (k - 0.5) * BIN_K, (k + 0.5) * BIN_K
            if zones and zones[-1][1] == low:
                zones[-1][1] = high
            else:
                zones.append([low, high])
        return zones

    def zone(self, entity, head_c, room_c, now):
        """Input for ``holds``, None without evidence or the unit's reading.

        The unit's reading is kept relative to the room, so that it follows
        the forecast room temperature in later planned steps.
        """
        if not _number(head_c, -20, 60) or not _number(room_c, -20, 60):
            return None
        drives = self._zones(entity, now)
        if not drives:
            return None
        head = self._head(entity, now - HEAD_S)
        return {
            "offset_k": (head_c if head is None else head) - room_c,
            "drives": drives,
        }

    def summary(self, entity, now):
        """Compact state for display: learned zones and remaining evidence."""
        zones = self._zones(entity, now)
        return {
            "status": "avoiding" if zones else "collecting",
            "evidence": round(sum(self._bins(entity, now).values()), 1),
            "drive_zones_k": zones,
        }
