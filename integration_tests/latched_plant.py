"""A heating head that starts late and keeps running below its start setting.

Calibrated on ten days of a real multi-split head: 20 to 70 minutes until a
raised setpoint delivers, an idle floor near 330 W, 650 W and more once it
runs, and a room that settles back towards the building mass within an hour.
"""

from math import exp, pi, sin
import random

from custom_components.climatiq.core import device_response as dr
from custom_components.climatiq.core import mpc_learning, mpc_policy
from custom_components.climatiq.mpc import _can_lower, _setpoint_options

A = "climate.a"
LOW, HIGH = 21.5, 23.0
MIDDLE = (LOW + HIGH) / 2


class LatchedPlant:
    """Starts after ``need`` K-minutes of demand, at a power set by the drive then.

    A start with a small drive runs gently near 510 W. After several raises it
    bursts, and the power comes down only slowly while the head keeps running.
    """

    def __init__(
        self, seed=1, room=22.2, outdoor=8.0, patience=(20, 60), instant=False
    ):
        self.rng = random.Random(seed)
        self.room, self.mass, self.mean_outdoor = room, 21.4, outdoor
        self.patience, self.instant = patience, instant
        self.running, self.demand, self.below = False, 0.0, 0
        self.need = self.rng.uniform(*patience)
        self.offset = 1.6
        self.watts, self.ts = 340.0, 1.7e9
        self.head, self.head_ts = round((room + 1.6) * 2) / 2, self.ts
        self.history = [room] * 4
        self.starts, self.age = 0, 0

    @property
    def outdoor(self):
        return self.mean_outdoor + 2 * sin(2 * pi * self.age / 1440)

    def minute(self, setpoint):
        self.age += 1
        if self.age % 60 == 0:
            # The probe offset wanders, as measured (1.6 K, deviation 0.7 K).
            step = self.rng.gauss(0, 0.15)
            self.offset = min(2.3, max(1.1, self.offset + step))
        head = self.room + self.offset
        drive = setpoint - head
        if self.instant:
            self.running = drive > 0
            goal = 340 + (170 + 400 * drive if drive > 0 else 0)
            speed = 5
        elif self.running:
            goal = min(1800, max(500, 510 + 400 * drive))
            # Quick to rise, slow to come down.
            speed = 8 if goal > self.watts else 50
            self.below = self.below + 1 if drive < -0.7 else 0
            if self.below >= 10:
                self.running, self.demand = False, 0.0
                self.need = self.rng.uniform(*self.patience)
        else:
            goal, speed = 340, 5
            gain = max(0.35, drive) if drive >= -0.1 else -0.5
            self.demand = max(0.0, self.demand + gain)
            if self.demand >= self.need:
                self.running, self.below = True, 0
                self.starts += 1
        self.watts += (goal - self.watts) * (1 - exp(-1 / speed))
        heat = min(2.8, max(0, self.watts - 330) / 330 * 1.7)
        self.room += (heat - (self.room - self.mass)) / 60
        self.mass += (
            (self.room - self.mass) / 20 - (self.mass - self.outdoor) / 300
        ) / 60
        self.ts += 60
        reading = round(head * 2) / 2
        if reading != self.head:
            # The unit reports on change only.
            self.head, self.head_ts = reading, self.ts

    def tick(self, setpoint):
        for _ in range(5):
            self.minute(setpoint)
        self.history = [*self.history[1:], self.room]

    def frame(self, setpoint):
        return {
            "ts": self.ts,
            "outdoor_c": self.outdoor,
            "power_w": round(self.watts),
            "power_fresh": True,
            "units": [
                {
                    "entity": A,
                    "temperature": "sensor.a",
                    "mode": "heat",
                    "setpoint_c": setpoint,
                    "fan": 20,
                    "quiet": False,
                    "room_c": round(self.room, 2),
                    "trend": max(-1.5, min(1.5, self.history[-1] - self.history[0])),
                    "reported_ts": self.ts,
                    "head_c": self.head,
                    "head_ts": self.head_ts,
                    "air_k_h": 0,
                    "air_source": "",
                    "min_c": LOW,
                    "max_c": HIGH,
                    "target_c": MIDDLE,
                    "step_c": 0.5,
                    "device_min_c": 16,
                    "device_max_c": 30,
                    "options": [],
                }
            ],
        }


SLOTS = [{"price": 0.3, "solar_kw": 0, "flat": True, "outdoor_c": 8.0}] * 8


def released_step(model, response, frame, setpoint):
    """One planning quarter exactly as released before delays were learned."""
    room = frame["units"][0]
    targets = dr.targets(
        response, A, room["room_c"], 20, low=16, high=30, step=0.5, origin=16
    )
    lower = _can_lower(setpoint, room["head_c"], dr.threshold(response, A))
    limit = dr.ceiling(response, A, room["room_c"], 20)
    room["options"], offered = _setpoint_options(
        room, room, lower, False, targets, limit
    )
    if offered:
        room["response_targets"] = offered
    plan = mpc_policy.plan(
        model,
        frame,
        SLOTS,
        None,
        predictor=dr.wrap(response, mpc_learning.predict),
        hours=2,
    )
    return plan["change"].get("setpoint_c", setpoint)


def simulate(plant, days, step=released_step, model=None, response=None):
    model, response = model or {}, response or {}
    setpoint, rows = 23.5, []
    for _ in range(days * 96):
        setpoint = step(model, response, plant.frame(setpoint), setpoint)
        for _ in range(3):
            if result := mpc_learning.observe(model, plant.frame(setpoint)):
                dr.observe(response, result)
            plant.tick(setpoint)
        rows.append((plant.room, setpoint, plant.watts))
    return rows, model, response


def metrics(rows):
    rooms = sorted(r[0] for r in rows)
    n = len(rooms)
    return {
        "mean": round(sum(rooms) / n, 2),
        "spread": round(rooms[int(n * 0.95)] - rooms[int(n * 0.05)], 2),
        "rms": round((sum((r - MIDDLE) ** 2 for r in rooms) / n) ** 0.5, 2),
        "outside": round(sum(not LOW <= r <= HIGH for r in rooms) / n, 3),
        "watts": round(sum(r[2] for r in rows) / n),
        "moves_day": round(
            sum(a[1] != b[1] for a, b in zip(rows, rows[1:])) / (n / 96), 1
        ),
    }
