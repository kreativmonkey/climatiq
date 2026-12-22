"""Online two-node zone model. Times are UTC seconds, rates are K/h.

Each probe observes one air node. Its hidden fabric node has five times
the heat capacity and a ten-hour time constant. Those are fixed priors:
room temperatures alone rarely identify all capacitances and conductances.
"""

from copy import deepcopy
from math import exp

from . import heating, ventilation

HORIZONS = (15, 30, 60, 120, 240, 480, 1440)
MAX_GAP = 1800


def _inputs(state, frame, ts):
    units = {}
    rooms = {}
    for unit in frame.get("units") or ():
        if not isinstance(unit, dict):
            continue
        sensor, entity = unit.get("temperature"), unit.get("entity")
        if not sensor or not entity:
            continue
        key = f"{unit.get('kind', 'air_to_air')}:{entity}"
        units[key] = unit
        room = heating.number(unit.get("room_c"))
        report = heating.number(unit.get("reported_ts"), ts)
        if room is not None and -50 < room < 80 and 0 <= ts - report <= MAX_GAP:
            if sensor not in rooms or rooms[sensor][0] < report:
                rooms[sensor] = (report, room)
    for key, unit in units.items():
        if unit["temperature"] in rooms:
            units[key] = dict(unit, room_c=rooms[unit["temperature"]][1])
    loads = heating.loads(units, frame.get("power_w"))
    groups = {}
    for sensor, (report, room) in rooms.items():
        controls = {k: u for k, u in units.items() if u["temperature"] == sensor}
        devices = state.get("homes", {}).get(sensor, {}).get("devices", {})
        metered = heating.number(frame.get("power_w"), -1) >= 0
        demand = {}
        for key, unit in controls.items():
            if unit.get("kind") == "radiator":
                continue
            if metered:
                demand[key] = heating.demand(unit, room)
            else:
                loads[key] *= devices.get(key, {}).get("capacity", 1)
        groups[sensor] = {
            "metered_demand": demand,
            "room_c": room,
            "report": report,
            "controls": controls,
            "loads": {k: loads[k] for k in controls},
        }
    return groups


def _exchange(zone, rooms):
    room = zone["room_c"]
    return sum(
        rate * (rooms[other] - room)
        for other, rate in zone.get("coupling", {}).items()
        if other in rooms
    )


def _step(zones, outdoor, dt):
    rooms = {key: z["room_c"] for key, z in zones.items()}
    for zone in zones.values():
        room = zone["room_c"]
        mass = zone.get("mass_c", room)
        heat = zone.get("delivered_k_h", 0)
        if "controls" in zone:
            heat = 0
            for key, unit in zone["controls"].items():
                load = heating.demand(unit, room) * zone["capacity"][key]
                if unit.get("setpoint_c") is None:
                    load = zone["loads"][key]
                mean, end = heating.emitter(
                    load, zone["outputs"][key], dt, unit.get("kind") == "radiator"
                )
                zone["outputs"][key] = end
                heat += mean * zone["gains"][key]
        ambient = 0 if outdoor is None else zone["loss_per_h"] * (outdoor - room)
        zone["room_c"] += dt * (
            ambient
            + 0.5 * (mass - room)
            + _exchange(zone, rooms)
            + ventilation.forecast_rate(zone.get("ventilation"), rooms, room, outdoor)
            + heat
        )
        zone["mass_c"] = mass + dt * 0.1 * (room - mass)


def simulate(zones, outdoor_c, minutes):
    """Pure forward simulation at constant weather and delivered heat.

    Pass a mapping from probe ID to room_c, loss_per_h and optional mass_c,
    delivered_k_h and coupling (peer ID to conductance per hour). Returns a
    new mapping suitable for chaining weather or heating intervals.
    """
    result = deepcopy(zones)
    while minutes > 0:
        step = min(5, minutes)
        _step(result, outdoor_c, step / 60)
        minutes -= step
    return result


def _forecast(zones, outdoor):
    result = {k: {} for k in zones}
    elapsed = 0
    for minutes in HORIZONS:
        while elapsed < minutes:
            _step(zones, outdoor, 5 / 60)
            elapsed += 5
        for key, zone in zones.items():
            result[key][str(minutes)] = round(zone["room_c"], 4)
    return result


def _links(home):
    # Require repeated evidence with both signs of gradient, to reject a
    # permanent temperature offset or a single shared warming event.
    return {
        peer: data["rate"]
        for peer, data in home.get("peers", {}).items()
        if min(data["positive"], data["negative"]) >= 6
        and data["rate"] >= 0.005
        and data["linked_error"] < 0.9 * data["base_error"]
    }


def _fit(home, window, room):
    hours = window["hours"]
    slope = (room - window["start"]) / hours
    if abs(slope) > 8:
        return
    loads = {k: v / hours for k, v in window["loads"].items()}
    total_load = sum(loads.values())
    gradient = window["ambient"] / hours
    peers = {k: v / hours for k, v in window["peers"].items()}
    links = _links(home)
    fabric = window["fabric"] / hours
    passive = home["loss"] * gradient + fabric
    exchange = sum(rate * peers.get(k, 0) for k, rate in links.items())
    delivered = sum(home["devices"][k]["gain"] * load for k, load in loads.items())
    error = slope - passive - exchange - delivered
    sample = window.get("ventilation")
    if sample and sample["hours"] == hours:
        sample = dict(sample, power=sample["power"] / hours)
    else:
        sample = None
    adjustment = ventilation.adjustment(home, sample, gradient)
    if sample and total_load < 0.02 and abs(gradient) >= 3:
        ventilation.learn(home, sample, gradient, slope - fabric - exchange, error)
    error -= adjustment
    home["trend"] = 0.45 * home.get("trend", 0) + 0.55 * slope
    home["samples"] += 1
    home["rate_mae"] += 0.08 * (abs(error) - home["rate_mae"])
    residual = min(2, max(-2, error))
    if total_load >= 0.1:
        heating.learn(home["devices"], loads, residual)
    elif total_load < 0.02 and abs(gradient) >= 3:
        home["loss"] = min(0.3, max(0.001, home["loss"] + 0.03 * residual / gradient))
        home["passive"] += 1
        for peer, delta in peers.items():
            if abs(delta) < 1:
                continue
            data = home["peers"].setdefault(
                peer,
                {
                    "positive": 0,
                    "negative": 0,
                    "rate": 0.0,
                    "base_error": 0.0,
                    "linked_error": 0.0,
                },
            )
            # Fit candidate links against the unexplained passive slope.
            innovation = residual + (links.get(peer, 0) - data["rate"]) * delta
            # Compare before updating, against the same model without this link.
            base_error = innovation + data["rate"] * delta
            data["base_error"] = 0.96 * data["base_error"] + abs(base_error)
            data["linked_error"] = 0.96 * data["linked_error"] + abs(innovation)
            data["rate"] = min(0.2, max(0, data["rate"] + 0.05 * innovation / delta))
            if base_error * delta > 0:
                data["positive" if delta > 0 else "negative"] += 1


def _advance(home, current, previous, neighbors, outdoor, seconds):
    hours = seconds / 3600
    room = previous["room_c"]
    mean = (current["room_c"] + room) / 2
    mass = home["mass"]
    home["mass"] = mean + (mass - mean) * exp(-hours / 10)
    outputs = {}
    loads = {}
    for key, load in previous["loads"].items():
        loads[key], outputs[key] = heating.emitter(
            load, home["outputs"][key], hours, key.startswith("radiator:")
        )
    heating.learn_capacity(home["devices"], previous["metered_demand"], loads, hours)
    home["outputs"] = outputs
    if outdoor is None or any(
        u.get("mode") not in ("heat", "off") for u in previous["controls"].values()
    ):
        home.pop("window", None)
        return
    w = home.setdefault(
        "window",
        {
            "start": room,
            "report": previous["report"],
            "hours": 0,
            "ambient": 0,
            "fabric": 0,
            "loads": {},
            "peers": {},
        },
    )
    w["hours"] += hours
    w["ambient"] += (outdoor - mean) * hours
    w["fabric"] += 0.5 * (mass - mean) * hours
    air = previous.get("ventilation")
    next_air = current.get("ventilation")
    if air and next_air and air["signature"] == next_air["signature"]:
        sample = w.setdefault(
            "ventilation", dict(signature=air["signature"], power=0.0, hours=0.0)
        )
        if sample["signature"] == air["signature"]:
            sample["power"] += air["power"] * hours
            sample["hours"] += hours
    for key, load in loads.items():
        w["loads"][key] = w["loads"].get(key, 0) + hours * load
    for key, other in neighbors.items():
        if key != current["sensor"]:
            w["peers"][key] = w["peers"].get(key, 0) + hours * (other["room_c"] - room)
    if w["hours"] >= 1 / 6 and current["report"] > w["report"]:
        _fit(home, w, current["room_c"])
        del home["window"]


def _calibrate(home, horizon, room, physics):
    """Fit the response of the *occupied, controlled* room at each lead time.

    The physical rollout holds device commands fixed. Real thermostats change
    output and users intervene. Fit bounded corrections from previously scored
    deltas only. A ridge prior shrinks noisy forecasts toward persistence.
    """
    delta = physics - room
    trend = home.get("trend", 0)
    x = (delta, trend)
    stats = home.get("calibration", {}).get(horizon)
    if not stats or stats[0] < 12:
        return physics, x
    _, aa, ab, bb, ay, by = stats
    aa += 0.25
    bb += 0.25
    det = aa * bb - ab * ab
    a = min(1.25, max(0, (ay * bb - by * ab) / det))
    b = min(1, max(-1, (by * aa - ay * ab) / det))
    return round(room + a * delta + b * trend, 4), x


def _score(home, group, ts):
    for horizon, pending in home["pending"].items():
        while pending and pending[0][0] <= ts:
            due, forecast, baseline, (a, b) = pending.pop(0)
            if ts - due > 300 or abs(group["report"] - due) > 300:
                continue
            errors = home["errors"].setdefault(horizon, [])
            errors.append(
                [abs(group["room_c"] - forecast), abs(group["room_c"] - baseline)]
            )
            del errors[:-96]
            delta = group["room_c"] - baseline
            stats = home.setdefault("calibration", {}).setdefault(horizon, [0.0] * 6)
            for i, value in enumerate((1, a * a, a * b, b * b, a * delta, b * delta)):
                stats[i] = 0.99 * stats[i] + value


def _snapshot(state, groups, air):
    zones = {}
    for key, group in groups.items():
        home = state.get("homes", {}).get(key, {})
        same = sorted(group["controls"]) == home.get("hardware")
        gains = {
            k: home.get("devices", {}).get(k, heating.equipment(u))["gain"]
            for k, u in group["controls"].items()
        }
        outputs = {
            k: home.get("outputs", {}).get(k, v) for k, v in group["loads"].items()
        }
        zones[key] = dict(
            group,
            gains=gains,
            capacity={
                k: home.get("devices", {}).get(k, {}).get("capacity", 1) for k in gains
            },
            outputs=outputs,
            loss_per_h=home.get("loss", 0.035),
            mass_c=home.get("mass", group["room_c"]),
            coupling=_links(home),
            ventilation=ventilation.prepared(home, air.get(key)) if same else None,
        )
    return zones


def observe(state, frame):
    """Consume ordered frames. Integrate previous inputs before fitting or issuing forecasts."""
    ts = heating.number(frame.get("ts"))
    if ts is None or ("ts" in state and ts <= state["ts"]):
        return
    groups = _inputs(state, frame, ts)
    outdoor = heating.number(frame.get("outdoor_c"))
    air = ventilation.observations(frame, groups, outdoor)
    for key, measurement in air.items():
        if measurement["sample"]:
            groups[key]["ventilation"] = measurement["sample"]
    elapsed = ts - state.get("ts", ts)
    prior = state.get("previous", {})
    due = {}
    for key, group in groups.items():
        group["sensor"] = key
        home = state.setdefault("homes", {}).setdefault(
            key,
            dict(
                loss=0.035,
                devices={},
                peers={},
                samples=0,
                passive=0,
                rate_mae=1.0,
                errors={},
                pending={},
            ),
        )
        previous = prior.get(key)
        hardware = sorted(group["controls"])
        if hardware != home.get("hardware"):
            home.update(hardware=hardware, errors={}, pending={}, calibration={})
            home.pop("ventilation", None)
            previous = None
        if previous and elapsed <= MAX_GAP:
            _score(home, group, ts)
            _advance(home, group, previous, prior, state["outdoor"], elapsed)
        else:
            home.pop("window", None)
            home.update(outputs={}, pending={}, trend=0.0)
            if elapsed > MAX_GAP or key not in prior:
                home["mass"] = group["room_c"]
        for device, unit in group["controls"].items():
            home["devices"].setdefault(device, heating.equipment(unit))
            home["outputs"].setdefault(device, group["loads"][device])
        if outdoor is not None:
            for minutes in HORIZONS:
                queue = home["pending"].setdefault(str(minutes), [])
                target = ts + minutes * 60
                if not queue or target - queue[-1][0] >= max(600, minutes * 5):
                    due.setdefault(key, []).append((str(minutes), target))
    # Persist only JSON primitives needed for the next interval.
    state.update(
        ts=ts,
        outdoor=outdoor,
        previous={
            k: dict(
                {"ventilation": g["ventilation"]} if "ventilation" in g else {},
                room_c=g["room_c"],
                report=g["report"],
                loads=g["loads"],
                metered_demand=g["metered_demand"],
                controls={d: {"mode": u.get("mode")} for d, u in g["controls"].items()},
            )
            for k, g in groups.items()
        },
    )
    if due:
        forecasts = _forecast(_snapshot(state, groups, air), outdoor)
        for key, targets in due.items():
            for horizon, target in targets:
                room = groups[key]["room_c"]
                home = state["homes"][key]
                prediction, features = _calibrate(
                    home, horizon, room, forecasts[key][horizon]
                )
                home["pending"][horizon].append(
                    [target, prediction, room, list(features)]
                )


def _quality(home):
    result = {}
    for minutes in HORIZONS:
        errors = home.get("errors", {}).get(str(minutes), [])
        n = len(errors)
        result[str(minutes)] = {
            "samples": n,
            "mae_c": sum(e[0] for e in errors) / n if n else None,
            "p90_abs_error_c": sorted(e[0] for e in errors)[(9 * n - 1) // 10]
            if n
            else None,
            "persistence_mae_c": sum(e[1] for e in errors) / n if n else None,
        }
    return result


def profiles(state, frame):
    """Read-only estimates. Confidence is a recovery heuristic, not a probability."""
    ts = heating.number(frame.get("ts"))
    if ts is None:
        return {}
    groups = _inputs(state, frame, ts)
    outdoor = heating.number(frame.get("outdoor_c"))
    air = ventilation.observations(frame, groups, outdoor)
    zones = _snapshot(state, groups, air)
    forecasts = _forecast(deepcopy(zones), outdoor)
    result = {}
    for key, zone in zones.items():
        home = state.get("homes", {}).get(key, {})
        same = sorted(zone["controls"]) == home.get("hardware")
        quality = _quality(home if same else {})
        hour = quality["60"]
        heat_samples = min(
            home.get("devices", {}).get(d, {}).get("samples", 0) for d in zone["gains"]
        )
        evidence = min(
            1, heat_samples / 24, home.get("passive", 0) / 24, hour["samples"] / 12
        )
        confidence = 0.0
        if (
            evidence
            and outdoor is not None
            and all(u.get("mode") in ("heat", "off") for u in zone["controls"].values())
        ):
            confidence = evidence / (1 + hour["mae_c"] + home["rate_mae"])
            confidence *= min(
                1, (hour["persistence_mae_c"] + 0.1) / (hour["mae_c"] + 0.1)
            )
            confidence *= max(0, 1 - (ts - zone["report"]) / MAX_GAP)
        delivered = sum(
            gain
            * (zone["outputs"][d] if d.startswith("radiator:") else zone["loads"][d])
            for d, gain in zone["gains"].items()
        )
        capacities = {
            k: zone["gains"][k] * zone["capacity"][k]
            for k, unit in zone["controls"].items()
            if unit.get("available", True)
        }
        active = [
            v for k, v in capacities.items() if zone["controls"][k]["mode"] == "heat"
        ]
        # The relay can start at most one head per idle probe. The slower
        # eligible head is the conservative estimate until the start is known.
        available = sum(active) if active else min(capacities.values(), default=0.0)
        result[key] = dict(
            recovery_k_h=available,
            loss_per_h=zone["loss_per_h"],
            heat_k_h=sum(
                gain * zone["capacity"][k] for k, gain in zone["gains"].items()
            ),
            delivered_k_h=delivered,
            mass_c=zone["mass_c"],
            coupling=zone["coupling"],
            confidence=confidence,
            samples=home.get("samples", 0),
            heat_samples=heat_samples,
            passive_samples=home.get("passive", 0),
            rate_mae_k_h=home.get("rate_mae"),
            forecast_c={
                h: _calibrate(home if same else {}, h, zone["room_c"], t)[0]
                for h, t in forecasts[key].items()
            },
            physical_forecast_c=forecasts[key],
            selected_forecast_c={
                h: zone["room_c"]
                if quality[h]["samples"] >= 12
                and quality[h]["mae_c"] >= quality[h]["persistence_mae_c"]
                else _calibrate(home if same else {}, h, zone["room_c"], t)[0]
                for h, t in forecasts[key].items()
            },
            quality=quality,
        )
        if key in air:
            result[key]["ventilation"] = ventilation.diagnostics(
                home if same else {},
                air[key],
                0 if outdoor is None else outdoor - zone["room_c"],
            )
    return result
