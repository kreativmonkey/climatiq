"""Known-answer joint rollouts. No device I/O, clock, or training data needed."""

from copy import deepcopy

import pytest

from custom_components.climatiq.core.mpc_policy import plan


def room(**changes):
    return {
        "entity": "climate.living",
        "room_c": 22.0,
        "min_c": 21.0,
        "max_c": 23.0,
        "mode": "heat",
        "setpoint_c": 22.0,
        "fan": 40,
        "trend": 0.0,
        "reported_ts": 1000.0,
        "options": [],
        **changes,
    }


def frame(*rooms):
    return {"ts": 1000.0, "units": list(rooms), "outdoor_c": 0.0, "power_w": 500.0}


def slots(*prices, solar=0):
    return [{"price": p, "solar_kw": solar, "outdoor_c": None} for p in prices]


def steady(state, current, actions):
    return {
        "rooms_c": [u["room_c"] for u in actions],
        "power_w": 600,
        "confidence": 0,
    }


def test_joint_power_solar_and_tariff_counted_once_without_actions():
    current = frame(room(), room(entity="climate.bed"))
    initial = deepcopy(current)
    window = slots(*([0.3] * 96), solar=0.4)
    result = plan({}, current, window, 0.08, predictor=steady)
    assert current == initial
    assert result["power_w"] == [600] * 96
    assert result["energy_kwh"] == pytest.approx(14.4)
    assert result["cost_eur"] == pytest.approx((0.2 * 0.3 + 0.4 * 0.08) * 24)
    assert result["index"] is None and result["change"] == {}
    assert result["steps"] == [{"index": None, "change": {}}] * 30
    assert result["rooms_c"] == [[22, 22]] * 30
    assert result["confidence"] == 0
    assert plan({}, current, window, None, predictor=steady)[
        "cost_eur"
    ] == pytest.approx(4.32)
    assert plan({}, current, window[:2], 0.08, predictor=steady)["cost_eur"] is None


def test_forecast_advances_measurements_without_mutating_the_initial_frame():
    calls = []

    def forecast(state, current, actions):
        calls.append(
            (
                current["ts"],
                current["power_w"],
                current["outdoor_c"],
                actions[0]["trend"],
            )
        )
        return {
            "rooms_c": [actions[0]["room_c"] - 0.125],
            "power_w": current["power_w"] + 100,
            "confidence": 0.6,
        }

    window = slots(0.2, 0.2)
    window[1]["outdoor_c"] = -5
    result = plan({}, frame(room()), window, None, predictor=forecast, hours=2)
    assert calls[:3] == [
        (1000, 500, 0, 0),
        (1900, 600, -5, -0.125),
        (2800, 700, -5, -0.125),
    ]
    assert result["rooms_c"][-1] == [21]
    assert result["power_w"][-1] == 1300


def test_prefers_fan_reduction_inside_band_even_with_no_history():
    current = frame(room(options=[{"setpoint_c": 21.5}, {"fan": 20}]))
    result = plan({}, current, [], None, predictor=steady)
    assert (result["index"], result["change"], result["reason"]) == (
        0,
        {"fan": 20},
        "quieter",
    )
    assert result["cost_eur"] is None
    assert all(not s["change"] for s in result["steps"][1:])


def heating(state, current, actions):
    def delta(u):
        if u["mode"] == "off":
            return -0.1
        return (u["setpoint_c"] - 22) * 0.2 + (u["fan"] - 40) * 0.005

    return {
        "rooms_c": [u["room_c"] + delta(u) for u in actions],
        "power_w": 500 + sum(delta(u) * 1000 for u in actions),
        "confidence": 0.9,
    }


@pytest.mark.parametrize(
    "change", [{"setpoint_c": 22.5}, {"fan": 60}, {"mode": "heat"}]
)
def test_cold_room_has_priority_over_noise_and_high_prices(change):
    current = frame(
        room(options=[{"fan": 20}]),
        room(
            entity="climate.office",
            mode="off" if "mode" in change else "heat",
            room_c=20.5,
            options=[change],
        ),
    )
    result = plan({}, current, slots(*([5.0] * 8)), None, predictor=heating)
    assert result["index"] == 1
    assert result["change"] == change
    assert result["reason"] == "more_heat"


def test_replan_from_measurement_and_hold_fan_if_it_would_get_too_cold():
    current = frame(room(options=[{"fan": 20}]))
    assert plan({}, current, [], None, predictor=heating)["change"] == {"fan": 20}
    current["units"][0]["room_c"] = 21.05
    assert plan({}, current, [], None, predictor=heating)["change"] == {}


def test_preheat_ahead_of_higher_prices_instead_of_waiting_for_a_deficit():
    def predict(state, current, actions):
        u = actions[0]
        boost = u["setpoint_c"] > 22
        return {
            "rooms_c": [u["room_c"] + (0.25 if boost else -0.125)],
            "power_w": 1000 if boost else 300,
            "confidence": 1,
        }

    current = frame(room(room_c=21.5, target_c=21.1, options=[{"setpoint_c": 22.5}]))
    cheap = slots(0.05, 0.05, *([0.8] * 6))
    result = plan({}, current, cheap, 0, predictor=predict)
    assert result["change"] == {"setpoint_c": 22.5}
    assert min(t[0] for t in result["rooms_c"]) >= 21
    assert result["steps"][2]["change"] == {"setpoint_c": 22}
    later = slots(0.8, 0.8, *([0.05] * 6))
    assert plan({}, current, later, 0, predictor=predict)["change"] == {}
    pv = slots(*([0.8] * 8))
    pv[0]["solar_kw"] = pv[1]["solar_kw"] = 1.0
    assert plan({}, current, pv, 0.05, predictor=predict)["change"] == {
        "setpoint_c": 22.5
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"power_w": -30},
        {"power_w": float("nan")},
        {"rooms_c": [26]},
        {"rooms_c": []},
        {"confidence": 1.1},
    ],
)
def test_reject_invalid_plant_predictions(bad):
    def predict(*args):
        return {**steady(*args), **bad}

    with pytest.raises(ValueError):
        plan({}, frame(room()), [], None, predictor=predict)


def test_no_mixed_modes_or_unsupported_commands():
    with pytest.raises(ValueError):
        plan({}, frame(room(), room(mode="cool")), [], None, predictor=steady)
    invalid = [
        {"mode": "cool"},
        {"fan": -1},
        {"setpoint_c": 28},
        {"fan": 20, "setpoint_c": 21.5},
    ]
    result = plan({}, frame(room(options=invalid)), [], None, predictor=steady)
    assert result["change"] == {}


def test_stalled_cold_room_receives_approved_help_even_with_untrained_model():
    current = frame(
        room(room_c=20.6, options=[{"setpoint_c": 22.5}]),
        room(entity="climate.bed", options=[{"fan": 20}]),
    )
    result = plan({}, current, [], None, predictor=steady)
    assert result["index"] == 0
    assert result["change"] == {"setpoint_c": 22.5}


def test_keep_hold_baseline_even_when_many_changes_seem_cheaper_initially():
    def delayed_loss(state, current, actions):
        # A fan decrease looks beneficial for a slot. Loss of delivered heat
        # only appears after 15 min and persists through immediate reversal.
        return {
            "rooms_c": [
                u["room_c"] - (0.5 if u["fan"] < 80 else 0) for u in current["units"]
            ],
            "power_w": 500,
            "confidence": 1,
        }

    current = frame(
        *[
            room(entity=f"climate.{i}", fan=80, room_c=21.25, options=[{"fan": 60}])
            for i in range(5)
        ]
    )
    result = plan({}, current, [], None, predictor=delayed_loss)
    assert result["change"] == {}


def test_real_model_during_warmup_prefers_the_quieter_first_move():
    current = frame(
        room(
            room_c=22.22,
            trend=0.4,
            setpoint_c=24,
            min_c=21.5,
            max_c=22.5,
            options=[{"setpoint_c": 23.5}, {"fan": 20}],
        )
    )
    current.update(outdoor_c=10, power_w=370)
    result = plan({}, current, [], None)
    assert result["change"] == {"fan": 20}
    assert result["steps"][1]["change"] == {"setpoint_c": 23.5}


def test_repeated_mode_switches_are_not_a_valid_way_to_exploit_prices():
    current = frame(
        room(mode="off", room_c=20.9, target_c=21.1, options=[{"mode": "heat"}])
    )

    def predict(state, current, actions):
        on = actions[0]["mode"] == "heat"
        return {
            "rooms_c": [actions[0]["room_c"] + (0.25 if on else -0.05)],
            "power_w": 1000 if on else 20,
            "confidence": 1.0,
        }

    result = plan(
        {}, current, slots(0, *([0.85] * 7)), None, predictor=predict, hours=2
    )
    assert result["steps"][0]["change"] == {"mode": "heat"}
    assert result["steps"][1]["change"] == {}
    assert result["steps"][2]["change"] == {"mode": "off"}


def test_stale_power_is_replaced_by_the_model_in_later_steps():
    freshness = []

    def forecast(state, current, actions):
        freshness.append(current["power_fresh"])
        return steady(state, current, actions)

    current = {**frame(room()), "power_fresh": False}
    plan({}, current, [], None, predictor=forecast)
    assert freshness == [False] + [True] * 95
    assert not current["power_fresh"]


def test_prefer_quieter_fan_when_returning_from_slight_overheating():
    def forecast(state, current, actions):
        # Both options bring the room into band. A fan change is less
        # well represented than holding, so it has a larger risk reserve.
        return {
            "rooms_c": [min(22.94, actions[0]["room_c"] - 0.1)],
            "power_w": 400,
            "confidence": 0.0
            if actions[0]["fan"] != current["units"][0]["fan"]
            else 1.0,
        }

    current = frame(room(room_c=23.1, options=[{"fan": 20}]))
    assert plan({}, current, [], None, predictor=forecast)["change"] == {"fan": 20}


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("fixed", [None, 0.42, -1])
def test_flat_consumption_and_real_total(enabled, fixed):
    from custom_components.climatiq.mpc import _price_window
    from integration_tests.test_economic_slots import NOW

    current = frame(room(options=[{"setpoint_c": 21.5}]))

    def forecast(state, current, actions):
        return {
            **steady(state, current, actions),
            "confidence": 1,
            "power_w": 600 - 50 * (actions[0]["setpoint_c"] < 22),
        }

    window = _price_window(
        {}, {"economic_control": enabled, "fixed_eur_kwh": fixed}, NOW, {}
    )
    result = plan({}, current, window, None, predictor=forecast)
    assert result["change"] == {"setpoint_c": 21.5}
    assert result["energy_kwh"] == pytest.approx(13.2)
    if fixed == 0.42:
        assert result["cost_eur"] == pytest.approx(13.2 * fixed)
    else:
        assert result["cost_eur"] is None


def test_nominal_ranking_beats_hold():
    def forecast(state, current, actions):
        return {
            **steady(state, current, actions),
            "confidence": 1,
            "power_w": 600 - 50 * (actions[0]["setpoint_c"] < 22),
        }

    result = plan(
        {}, frame(room(options=[{"setpoint_c": 21.5}])), [], None, predictor=forecast
    )
    assert result["change"] == {"setpoint_c": 21.5}
    assert result["cost_eur"] is None


def test_dynamic_shift_requires_permission():
    from custom_components.climatiq.mpc import _price_window
    from integration_tests.test_economic_slots import NOW, CONFIG, plan as context

    data = context()
    data["prices"][0]["eur_per_kwh"] = 0.05
    data["prices"][1]["eur_per_kwh"] = 0.85
    data["pv_production"] = []
    data["current_surplus_kw"] = 0
    current = frame(room(options=[{"setpoint_c": 22.5}]))

    def forecast(state, current, actions):
        # Preheating during the first hour saves slightly less in hour two.
        early = current["ts"] < 4600
        boost = actions[0]["setpoint_c"] > 22
        warm = current["units"][0]["room_c"] > 22
        return {
            "rooms_c": [22.1 if warm or (early and boost) else 22],
            "power_w": 300
            + (
                800
                if early and boost and not warm
                else 750
                if current["ts"] == 4600 and not warm
                else 0
            ),
            "confidence": 1,
        }

    def solve(enabled):
        window = _price_window(data, {**CONFIG, "economic_control": enabled}, NOW, {})
        if not enabled:
            assert [s["price"] for s in window] == pytest.approx([0.45] * 96)
        return plan({}, current, window, 0.08, predictor=forecast, hours=2)

    flat, shift = solve(False), solve(True)
    assert flat["change"] == {} and flat["cost_eur"] is None
    assert shift["energy_kwh"] > flat["energy_kwh"]
    assert (
        shift["cost_eur"]
        < sum(
            w * p for w, p in zip(flat["power_w"], [0.05] * 4 + [0.85] * 4, strict=True)
        )
        / 4000
    )


@pytest.mark.parametrize("price", [0, -0.25])
def test_no_waste_at_nonpositive_prices(price):
    def forecast(state, current, actions):
        return {
            **steady(state, current, actions),
            "power_w": 1000 if actions[0]["setpoint_c"] > 22 else 300,
        }

    result = plan(
        {},
        frame(room(options=[{"setpoint_c": 22.5}])),
        slots(*([price] * 96)),
        None,
        predictor=forecast,
    )
    assert result["energy_kwh"] == pytest.approx(7.2)


def test_persistent_cold_cost_and_early_recovery():
    from custom_components.climatiq.core.mpc_policy import _advance, _Path

    current = frame(
        room(room_c=20.7, target_c=21, fan=0, options=[{"setpoint_c": 22.5}])
    )

    def cold(state, current, actions):
        return {"rooms_c": [20.7], "power_w": 0, "confidence": 1}

    path = _Path(current)
    costs = []
    for _ in range(8):
        previous = path.score
        path = _advance(path, (None, {}), cold, {}, slots(0)[0], None, False)
        costs.append(path.score - previous)
    assert sum(costs) > 8 * costs[0]
    assert costs == pytest.approx(
        [costs[0] * f for f in (1, 1.25, 1.5, 1.75, 2, 2, 2, 2)]
    )

    def recover(state, current, actions):
        return {
            **cold(state, current, actions),
            "rooms_c": [21 if actions[0]["setpoint_c"] > 22 else 20.7],
        }

    assert plan({}, current, [], None, predictor=recover)["change"] == {
        "setpoint_c": 22.5
    }


@pytest.mark.parametrize("price", [3, 5])
def test_extreme_price_still_corrects_cold(price):
    current = frame(room(room_c=20.7, options=[{"setpoint_c": 22.5}]))

    def forecast(state, current, actions):
        heating = actions[0]["setpoint_c"] > 22
        return {
            "rooms_c": [21 if heating else 20.7],
            "power_w": 2400 if heating else 300,
            "confidence": 1,
        }

    result = plan({}, current, slots(*([price] * 96)), None, predictor=forecast)
    assert result["change"] == {"setpoint_c": 22.5}
    assert result["cost_eur"] == pytest.approx(price * result["energy_kwh"])


def test_zero_fixed_tariff_still_prefers_lower_consumption():
    from custom_components.climatiq.mpc import _price_window
    from integration_tests.test_economic_slots import NOW

    def forecast(state, current, actions):
        return {
            **steady(state, current, actions),
            "confidence": 1,
            "power_w": 560 if actions[0]["setpoint_c"] < 22 else 600,
        }

    current = frame(room(options=[{"setpoint_c": 21.5}]))
    window = _price_window({}, {"fixed_eur_kwh": 0.0}, NOW, {})
    result = plan({}, current, window, None, predictor=forecast)
    assert result["energy_kwh"] == pytest.approx(13.44)
    assert result["cost_eur"] == 0


@pytest.mark.parametrize("target", [None, 22.4])
def test_flat_heat_holds_near_comfort_target(target):
    unit = room(options=[{"setpoint_c": 21.5}, {"setpoint_c": 22.5}])
    if target is not None:
        unit["target_c"] = target

    def forecast(state, current, actions):
        u = actions[0]
        offset = u["setpoint_c"] - 22
        return {
            "rooms_c": [u["room_c"] + 0.25 * offset],
            "power_w": 600 + 800 * offset,
            "confidence": 0.95,
        }

    result = plan({}, frame(unit), [], None, predictor=forecast)
    assert all(abs(t[0] - (target or 22)) <= 0.25 for t in result["rooms_c"][3:])


@pytest.mark.parametrize("enabled", [False, True])
def test_dip_requires_cheaper_preheat(enabled):
    from custom_components.climatiq.mpc import _price_window
    from integration_tests.test_economic_slots import NOW, CONFIG, plan as context, at

    data = context()
    data["prices"] = [
        {"start": at(i), "end": at(i + 30), "eur_per_kwh": 0.05 if i == 0 else 0.65}
        for i in range(0, 120, 30)
    ]
    config = {"price_entity": CONFIG["price_entity"], "economic_control": enabled}
    window = _price_window(data, config, NOW, {})

    def forecast(state, current, actions):
        u = actions[0]
        boost = u["setpoint_c"] > 22
        return {
            "rooms_c": [u["room_c"] + (0.20 if boost else -0.15)],
            "power_w": 750 if boost else 300,
            "confidence": 1,
        }

    current = frame(room(options=[{"setpoint_c": 22.5}]))
    result = plan({}, current, window, None, predictor=forecast)
    temps = [t[0] for t in result["rooms_c"][:8]]
    assert min(t[0] for t in result["rooms_c"]) >= 21
    if enabled:
        assert result["change"] == {"setpoint_c": 22.5}
        assert min(temps[:2]) > 22
        assert 21.5 <= min(temps[2:]) < 21.75
    else:
        assert min(temps) >= 21.75


def offset_loop(offset, temperature=21.2, setpoint=22):
    """Eight hours with a warm head sensor and a first-order room response."""
    from types import SimpleNamespace
    from app.control import control
    from custom_components.climatiq.mpc import _options

    native = SimpleNamespace(
        _fresh=lambda i: True,
        _unused_report=lambda i: True,
        entry=SimpleNamespace(data={}),
        fan=SimpleNamespace(config={}),
    )

    def predict(state, current, actions):
        u = actions[0]
        gap = u["setpoint_c"] - offset - u["room_c"]
        return {
            "rooms_c": [u["room_c"] + 0.3 * gap],
            "power_w": 50 * u["room_c"] + 900 * max(0, gap),
            "confidence": 0.8,
        }

    trace = []
    trend = 0
    for k in range(32):
        u = room(
            room_c=temperature,
            target_c=22,
            setpoint_c=setpoint,
            trend=trend,
            fresh=True,
        )
        p = dict(
            blocked=False,
            mode="heat",
            step_c=0.5,
            device_min_c=16,
            device_max_c=30,
            samples=[[182, temperature - trend / 5], [3, temperature]],
        )
        command = control(
            {
                "request_id": "a" * 32,
                "full_range": True,
                "outdoor_c": 0,
                "units": [dict(p, min_c=21, max_c=23, setpoint_c=setpoint)],
            }
        )["command"]
        _options(native, 0, p, u, None, command)
        result = plan(
            {}, {**frame(u), "ts": 1000 + 900 * k}, [], None, predictor=predict
        )
        setpoint = result["change"].get("setpoint_c", setpoint)
        after = result["rooms_c"][0][0]
        trend, temperature = after - temperature, after
        trace.append((temperature, setpoint))
    return trace


@pytest.mark.parametrize("offset", [0, 1, 2, 3])
def test_mpc_compensates_warm_head(offset):
    trace = offset_loop(offset, setpoint=21 + offset)
    assert all(abs(t - 22) <= 0.25 for t, _ in trace[-12:])


@pytest.mark.parametrize(("start", "setting"), [(21.2, 21), (22.8, 23), (22.5, 22.5)])
@pytest.mark.parametrize("offset", [0, 2])
def test_eight_hour_target_convergence_without_cycling(start, setting, offset):
    trace = offset_loop(offset, start, setting + offset)
    assert all(abs(t - 22) <= 0.25 for t, _ in trace[16:])
    assert len({sp for _, sp in trace[16:]}) == 1
    moves = [b - a for (_, a), (_, b) in zip(trace, trace[1:]) if b != a]
    assert sum(a * b < 0 for a, b in zip(moves, moves[1:])) <= 1


@pytest.mark.parametrize(("temp", "trend"), [(22.24, 0), (22.6, -0.09)])
def test_no_extra_step_while_cooling_or_near_target(temp, trend):
    current = frame(
        room(
            room_c=temp,
            trend=trend,
            target_c=22,
            setpoint_c=22.5,
            options=[{"setpoint_c": 22}],
        )
    )

    def predictor(state, current, actions):
        u = actions[0]
        return {
            "rooms_c": [u["room_c"] - 0.03 * (u["setpoint_c"] == 22)],
            "power_w": 500,
            "confidence": 1,
        }

    assert plan({}, current, [], None, predictor=predictor)["change"] == {}


@pytest.mark.parametrize("learned", [None, 22.4])
def test_home_target_replaces_away_target_at_resume(learned):
    from custom_components.climatiq.core.mpc_policy import _advance, _Path

    band = {"resume_ts": 2800, "home_min_c": 21, "home_max_c": 23}
    if learned is not None:
        band["home_target_c"] = learned
    unit = room(room_c=21.1, min_c=19, max_c=21.5, target_c=20, return_band=band)
    path = _Path(frame(unit))
    for target in [20, learned or 22, learned or 22]:
        path = _advance(path, (None, {}), steady, {}, slots(0.3)[0], None, False)
        assert path.frame["units"][0]["target_c"] == target


def test_device_quiet_preferred():
    current = frame(room(quiet=False, fan=20, options=[{"quiet": True}]))
    result = plan({}, current, [], None, predictor=steady)
    assert result["change"] == {"quiet": True}
    assert result["reason"] == "quieter"


def test_full_range_hot_closed_loop():
    trace = offset_loop(2, 23.6, 21)
    assert all(abs(t - 22) <= 0.25 for t, _ in trace[16:])
    assert len({sp for _, sp in trace[16:]}) == 1
    moves = [b - a for (_, a), (_, b) in zip(trace, trace[1:]) if b != a]
    assert sum(a * b < 0 for a, b in zip(moves, moves[1:])) <= 1


def test_full_range_hot_option():
    from types import SimpleNamespace
    from custom_components.climatiq.mpc import _options

    native = SimpleNamespace(
        _fresh=lambda i: True,
        _unused_report=lambda i: True,
        fan=SimpleNamespace(config={}),
    )
    u = room(room_c=23.6, setpoint_c=21, fresh=True, target_c=22)
    p = dict(
        blocked=False,
        mode="heat",
        step_c=0.5,
        device_min_c=16,
        device_max_c=30,
        samples=[[60, 23.6], [0, 23.6]],
    )
    _options(native, 0, p, u, None, None)
    assert {"setpoint_c": 20.5} in u["options"]
    p["head_c"] = 22
    u["options"].clear()
    _options(native, 0, p, u, None, None)
    assert {"setpoint_c": 20.5} not in u["options"]
    _options(native, 0, p, u, None, {"index": 0, "to_c": 20.5})
    assert {"setpoint_c": 20.5} not in u["options"]
