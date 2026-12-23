"""Sixteen hours of heating with a lagged head and minute room reports."""

from collections import deque

import pytest

from app.control import control
from custom_components.climatiq.native import _safe_step

LOW, HIGH = 21.5, 23.0


def simulate(offset, setpoint, room, disturbance, lag):
    """The head runs its own PI controller. Heat and losses are in K/min."""
    heat = integral = room / 2400
    reports = deque(maxlen=11)
    start, end, gain = disturbance
    next_step = 0
    for seconds in range(0, 16 * 3600, 30):
        head = room + offset
        error = setpoint - head
        integral = min(max(integral + 0.002 * error * 0.5, 0), 0.05)
        demand = min(max(0.02 * error + integral, 0), 0.05)
        heat += (demand - heat) * 0.5 / lag
        external = gain / 60 if start <= seconds / 3600 < end else 0
        room += 0.5 * (heat + external - room / 2400)
        if seconds % 60 == 0:
            reports.append((seconds, round(room, 1)))
        if seconds >= next_step:
            profile = dict(
                mode="heat",
                blocked=False,
                min_c=LOW,
                max_c=HIGH,
                device_min_c=16,
                device_max_c=30,
                step_c=0.5,
                head_c=head,
                setpoint_c=setpoint,
                samples=[[seconds - at, t] for at, t in reports],
            )
            command = control(
                dict(request_id="a" * 32, outdoor_c=0, full_range=True, units=[profile])
            )["command"]
            if command:
                assert _safe_step(profile, command)
                setpoint = command["to_c"]
                next_step = seconds + 900
        yield room, setpoint


@pytest.mark.parametrize("lag", [20, 40])
def test_conventional_closed_loop(lag):
    cases = {
        "cold head": (-2, 21.5, 23.6, (0, 0, 0)),
        "sun": (0, 22, 22.2, (1, 4, 1.5)),
        "strong sun": (0, 22, 22.2, (1, 3, 3)),
        "warm head and sun": (2, 24, 22.2, (1, 4, 1)),
        "cold head and sun": (-2, 20, 22, (1, 5, 0.8)),
        "cold start": (2, 21.5, 20.5, (0, 0, 0)),
        "after airing": (0, 21.5, 19, (0, 0, 0)),
        "open window": (0, 22, 22, (1, 2.5, -4)),
        "warm head and window": (2, 24, 22, (1, 2.5, -4)),
    }
    for name, (offset, start, room, disturbance) in cases.items():
        trace = list(simulate(offset, start, room, disturbance, lag))
        after = trace[int(disturbance[1] * 120) :]
        # An open window or cold initial condition imposes its own deficit.
        # Count subsequent undershoot from the first return to the floor.
        settled = trace
        if room < LOW or disturbance[2] < 0:
            recovery = next(i for i, (temp, _) in enumerate(after) if temp >= LOW)
            settled = after[recovery:]
        assert min(temp for temp, _ in settled) >= LOW - 0.3, name
        moves = [b - a for (_, a), (_, b) in zip(after, after[1:]) if b != a]
        assert sum(a * b < 0 for a, b in zip(moves, moves[1:])) <= 2, name
        assert LOW <= after[-1][0] <= HIGH, name
