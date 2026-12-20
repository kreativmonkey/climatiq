"""Sensible ventilation heat and its incremental effect on room temperature."""

from .heating import number

# Volumetric heat capacity of air in Wh/(m³ K) at typical indoor conditions.
AIR_HEAT = 0.335
MAX_RATE = 0.75
FORGET = 0.98
POWER_SCALE = 100


def _temperature(value):
    value = number(value)
    return value if value is not None and -60 <= value <= 80 else None


def _air_stream(raw, outdoor, room=None):
    raw = raw if isinstance(raw, dict) else {}
    flow = number(raw.get("flow_m3_h"), -1)
    flow = flow if 0 <= flow <= 100_000 else None
    supply = _temperature(raw.get("supply_c"))
    extract = _temperature(raw.get("extract_c"))
    extract_basis = "measured" if extract is not None else "unavailable"
    if "extract_c" not in raw and room is not None:
        extract = room
        extract_basis = "room"
    sensible = None
    recovery = None
    if flow is not None and supply is not None and extract is not None:
        sensible = AIR_HEAT * flow * (supply - extract)
        if outdoor is not None and abs(extract - outdoor) >= 2:
            fraction = (supply - outdoor) / (extract - outdoor)
            if 0 <= fraction <= 1:
                recovery = fraction
    return {
        "flow_m3_h": flow,
        "supply_c": supply,
        "extract_c": extract,
        "extract_basis": extract_basis,
        "recovery_fraction": recovery,
        "sensible_w": sensible,
        "source_id": raw.get("source_id")
        if isinstance(raw.get("source_id"), str)
        else None,
    }


def observations(frame, groups, outdoor):
    """Use one equal central supply share per distinct monitored room probe."""
    local_by_room = frame.get("local_ventilation")
    if not isinstance(local_by_room, dict):
        local_by_room = {}
    if "ventilation" not in frame and not local_by_room:
        return {}
    central = None
    central_ids = []
    mixed_room = None
    outdoor = _temperature(outdoor)
    if "ventilation" in frame:
        central = _air_stream(frame["ventilation"], outdoor)
        central_ids = sorted(
            {
                unit["temperature"]
                for unit in frame.get("units") or ()
                if isinstance(unit, dict)
                and isinstance(unit.get("temperature"), str)
                and unit.get("temperature")
                and unit.get("entity")
            }
        )
        if central_ids and all(key in groups for key in central_ids):
            mixed_room = sum(groups[key]["room_c"] for key in central_ids) / len(
                central_ids
            )
    observed = {}
    for key, group in groups.items():
        room = group["room_c"]
        local = (
            _air_stream(local_by_room[key], outdoor, room)
            if key in local_by_room
            else None
        )
        if central is None and local is None:
            continue
        streams = []
        if (
            central is not None
            and mixed_room is not None
            and (central["flow_m3_h"] is not None and central["supply_c"] is not None)
        ):
            streams.append(
                dict(
                    central,
                    fraction=1 / len(central_ids),
                    reference_c=mixed_room,
                    peer_ids=central_ids,
                )
            )
        if (
            local is not None
            and local["flow_m3_h"] is not None
            and local["supply_c"] is not None
        ):
            streams.append(dict(local, fraction=1, reference_c=room, peer_ids=[]))
        mode = (
            "mixed"
            if central is not None and local is not None
            else ("central" if central is not None else "local")
        )
        complete = (
            outdoor is not None
            and len(streams) == (2 if mode == "mixed" else 1)
            and all(s["sensible_w"] is not None for s in streams)
        )
        power = sum(
            AIR_HEAT * s["fraction"] * s["flow_m3_h"] * (s["supply_c"] - room)
            for s in streams
        )
        observed[key] = {
            "mode": mode,
            "central": central,
            "local": local,
            "system_sensible_w": central["sensible_w"] if central is not None else None,
            "sensible_w": power if streams else None,
            "sample": {
                "power": power,
                "signature": [
                    mode,
                    central_ids,
                    central["source_id"] if central is not None else None,
                    local["source_id"] if local is not None else None,
                    local["extract_basis"] if local is not None else None,
                ],
            }
            if complete
            else None,
            "streams": streams,
            "outdoor_c": outdoor,
        }
    return observed


def _coefficients(stats):
    if not stats or stats[0] < 6:
        return None
    n, x, w, y, xx, ww, xw, xy, wy = stats
    # Remove sensible power explained by the outdoor-to-room gradient. The
    # effective envelope loss already learns typical ventilation at that gradient.
    spread_x = xx - x * x / n
    cross_xw = xw - x * w / n
    slope_xw = cross_xw / spread_x if spread_x > 1e-8 else 0
    spread_w = ww - w * w / n - slope_xw * cross_xw
    if spread_w / n < 0.05**2:
        return None
    covariance = wy - w * y / n - slope_xw * (xy - x * y / n)
    return (x / n, w / n, slope_xw, min(1, max(0, covariance / spread_w)))


def _candidate(coefficients, gradient, power):
    x, w, slope_xw, gain = coefficients
    difference = power / POWER_SCALE - w - slope_xw * (gradient - x)
    return min(MAX_RATE, max(-MAX_RATE, gain * difference)), difference


def _validated(model):
    if not model:
        return False
    positive, negative, base, enhanced = model["validation"]
    return (
        min(positive, negative) >= 3
        and positive + negative >= 10
        and enhanced < 0.85 * base
    )


def _model(home, sample):
    model = home.get("ventilation")
    return (
        model
        if sample and model and model["signature"] == sample["signature"]
        else None
    )


def adjustment(home, sample, gradient):
    model = _model(home, sample)
    if _validated(model) and (coefficients := _coefficients(model["stats"])):
        return _candidate(coefficients, gradient, sample["power"])[0]
    return 0.0


def learn(home, sample, gradient, slope, baseline_error):
    """Validate predictions made before each new passive observation is fitted."""
    model = _model(home, sample)
    if model is None:
        model = {
            "signature": sample["signature"],
            "stats": [0.0] * 9,
            "validation": [0.0] * 4,
        }
        home["ventilation"] = model
    validation = model["validation"]
    for i, value in enumerate(validation):
        validation[i] = FORGET * value
    stats = model["stats"]
    power = sample["power"]
    if coefficients := _coefficients(stats):
        effect, difference = _candidate(coefficients, gradient, power)
        if abs(difference) >= 0.05:
            validation[0 if difference > 0 else 1] += 1
            validation[2] += abs(baseline_error)
            validation[3] += abs(baseline_error - effect)
    w = power / POWER_SCALE
    for i, value in enumerate(
        (
            1,
            gradient,
            w,
            slope,
            gradient**2,
            w * w,
            gradient * w,
            gradient * slope,
            w * slope,
        )
    ):
        stats[i] = FORGET * stats[i] + value


def prepared(home, observation):
    """Parameters for a forward rollout with measured supply as the initial anchor."""
    if observation and _validated(model := _model(home, observation["sample"])):
        if coefficients := _coefficients(model["stats"]):
            return dict(observation, coefficients=coefficients)
    return None


def forecast_rate(model, rooms, room, outdoor):
    if model is None or outdoor is None:
        return 0.0
    power = 0.0
    for stream in model["streams"]:
        supply = stream["supply_c"]
        if (recovery := stream["recovery_fraction"]) is not None:
            reference = room
            if ids := stream["peer_ids"]:
                reference = sum(rooms[key] for key in ids) / len(ids)
            supply += recovery * (reference - stream["reference_c"])
            supply += (1 - recovery) * (outdoor - model["outdoor_c"])
        power += AIR_HEAT * stream["fraction"] * stream["flow_m3_h"] * (supply - room)
    return _candidate(model["coefficients"], outdoor - room, power)[0]


def diagnostics(home, observation, gradient):
    sample = observation["sample"]
    model = _model(home, sample)
    return {
        **{
            key: observation[key]
            for key in ("mode", "central", "local", "system_sensible_w", "sensible_w")
        },
        "status": "partial"
        if sample is None
        else ("validated" if prepared(home, observation) else "learning"),
        "adjustment_k_h": adjustment(home, sample, gradient),
        "source_id": repr(sample["signature"]) if sample else "",
        "validation_samples": round(sum(model["validation"][:2]), 1) if model else 0,
    }
