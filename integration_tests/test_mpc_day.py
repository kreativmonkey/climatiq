"""Day-ahead MPC and startup history, with synthetic weather and metering."""

from datetime import UTC, datetime
from random import Random
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climatiq import mpc, mpc_forecast as meter
from custom_components.climatiq.ha_host import HomeAssistantHost
from custom_components.climatiq.core import (
    mpc_policy as policy,
    mpc_learning,
    response_score,
)
from integration_tests.test_economic_slots import NOW, CONFIG, at, plan as context
from integration_tests.test_mpc_policy import frame, room, steady
from integration_tests.test_fan_native import fan_plant as fan_plant, refresh
from integration_tests.test_mpc_live import PLANT, meters


def _responses(now=1000, count=96):
    """Stable settings, 0.1 K quantisation and unbiased prediction noise."""
    state = {}
    unit = room()
    for i in range(count):
        end = now - (count - 1 - i) * 900
        sign = 1 if i % 2 else -1
        measured = round(22 + sign * 0.004, 1)
        response_score.record(
            state,
            dict(
                origin={**frame(unit), "ts": end - 900},
                actions=[unit],
                deltas=[measured - 22],
                prediction=dict(rooms_c=[22 + sign * 0.04], power_w=500 + sign * 100),
                power_w=500 + sign * 10,
            ),
            end,
        )
    return state


@pytest.mark.parametrize("dynamic", [False, True])
def test_day_benchmark(dynamic):
    units = [
        room(
            entity=f"climate.r{i}",
            step_c=0.5,
            options=[{"setpoint_c": 22.5}, {"setpoint_c": 21.5}, {"fan": 20}],
        )
        for i in range(5)
    ]
    current = frame(*units)
    current["ts"] = 1800000000
    model = mpc_learning._new([u["entity"] for u in units])
    window = (
        [
            {
                "price": 0.05 if q < 24 else 0.6,
                "solar_kw": 0,
                "outdoor_c": 8 if q < 24 else -8,
            }
            for q in range(96)
        ]
        if dynamic
        else []
    )
    responses = _responses(current["ts"])
    start = perf_counter()
    result = policy.plan(model, current, window, None, responses=responses)
    elapsed = perf_counter() - start
    print("Five rooms", dynamic, elapsed, result["evaluations"])
    assert len(result["steps"]) == len(result["rooms_c"]) == 30
    # Per fine pass: 17 + 7 * 5 * 17. The extension starts from at most six paths.
    assert result["evaluations"] <= (2 if dynamic else 1) * 612 + 1080 and elapsed < 1
    trace = mpc._room_plans(current, result)["climate.r0"]
    assert trace["durations_minutes"] == [15] * 8 + [60] * 22
    curve = meter.forecast({}, current, result, [], UTC)
    assert curve["sources"] == ["mpc"] * 96 + [None] * 96
    assert sum(curve["power_w"][:96]) / 4000 == pytest.approx(
        result["energy_kwh"], abs=0.002
    )


def test_weather_independent_of_tariff():
    data = context()
    data["hourly_weather"] = [
        {"at": at(i * 60), "temperature_c": 8 - 4 * i} for i in range(4)
    ]
    window = mpc._price_window(data, CONFIG, NOW, {})
    assert len(window) == 96
    assert [s["outdoor_c"] for s in window[:12]] == [7.5 - i for i in range(12)]
    assert window[12]["outdoor_c"] == -4
    seen = []

    def record(state, current, actions):
        seen.append(current["outdoor_c"])
        return {**steady(state, current, actions), "confidence": 1}

    result = policy.plan({}, frame(room()), window, None, predictor=record)
    assert seen[-1] == 0 and result["weather_fallback"]
    assert result["confidence"] == 1 and result["cost_eur"] is None
    seen.clear()
    missing = policy.plan({}, frame(room()), [], None, predictor=record)
    assert seen == [0] * 96 and missing["weather_fallback"]
    full = policy.plan({}, frame(room()), [window[0]] * 96, None, predictor=record)
    assert not full["weather_fallback"]
    assert missing["confidence"] < full["confidence"] == 1


@pytest.mark.parametrize(
    "limit,value", [("MAX_EVALUATIONS", 10), ("BUDGET_SECONDS", 0)]
)
def test_budget(limit, value, monkeypatch):
    current = frame(room(options=[{"fan": 20}]))
    short = policy.plan({}, current, [], None, predictor=steady, hours=2)
    monkeypatch.setattr(policy, limit, value)
    calls = 0

    def counted(*args):
        nonlocal calls
        calls += 1
        return steady(*args)

    result = policy.plan({}, current, [], None, predictor=counted)
    assert calls == result["evaluations"]
    assert result["horizon_fallback"] == "budget"
    assert result["evaluations"] == short["evaluations"] + value
    assert result == {
        **short,
        "evaluations": calls,
        "horizon_fallback": "budget",
        "day_horizon_reason": "budget",
    }


def test_partial_coarse_plan_is_discarded(monkeypatch):
    current = frame(room(options=[{"fan": 20}]))
    short = policy.plan({}, current, [], None, predictor=steady, hours=2)
    monkeypatch.setattr(policy, "MAX_EVALUATIONS", 30)
    result = policy.plan({}, current, [], None, predictor=steady)
    assert result["horizon_fallback"] == "budget"
    assert result["evaluations"] == short["evaluations"] + policy.MAX_EVALUATIONS
    assert result["steps"] == short["steps"] and result["change"] == {"fan": 20}
    assert result["power_w"] == short["power_w"]


def test_day_economics():
    data = context()
    data["prices"] = [
        {
            "start": at(i * 60),
            "end": at((i + 1) * 60),
            "eur_per_kwh": 0.05 if i < 4 else 0.85,
        }
        for i in range(24)
    ]
    current = frame(room(options=[{"setpoint_c": 22.5}]))

    def thermal(state, f, actions):
        q = (f["ts"] - 1000) // 900
        boost = actions[0]["setpoint_c"] > 22
        warm = f["units"][0]["room_c"] > 22
        return {
            "rooms_c": [22.2 if q == 15 and boost or q < 20 and warm else 22],
            "power_w": 300 + 800 * boost + 3000 * (q == 16 and not warm),
            "confidence": 1,
        }

    def solve(enabled):
        window = mpc._price_window(
            data, {"price_entity": "sensor.p", "economic_control": enabled}, NOW, {}
        )
        return policy.plan({}, current, window, None, predictor=thermal)

    flat, shift = solve(False), solve(True)
    assert len(flat["steps"]) == 30 and all(not s["change"] for s in flat["steps"])
    assert shift["steps"][9]["change"] == {"setpoint_c": 22.5}
    assert min(t[0] for t in shift["rooms_c"]) >= 21 and shift["cost_eur"] is not None


def test_night_and_closed_loop():
    def weather(q):
        return -10 if 32 <= q % 96 < 56 else 10

    def thermal(state, f, actions):
        u = actions[0]
        heat = u["setpoint_c"] - 22
        loss = 0.26 if f["outdoor_c"] < 0 else 0
        delta = 0.1 * heat - loss + 0.08 * (22 - u["room_c"])
        return {
            "rooms_c": [u["room_c"] + delta],
            "power_w": 500 + 140 * heat + 500 * max(0, 21.7 - u["room_c"]),
            "confidence": 0.9,
        }

    def run(hours):
        u = room(min_c=21.7, target_c=22, step_c=0.5, device_min_c=22, device_max_c=25)
        energy = discomfort = 0
        for q in range(192):
            u["options"] = [
                {"setpoint_c": s}
                for s in (u["setpoint_c"] - 0.5, u["setpoint_c"] + 0.5)
                if 22 <= s <= 25
            ]
            f = frame(u)
            # With economic control off, the previous 2 h controller held measured weather.
            window = [
                {
                    "price": 0.3,
                    "solar_kw": 0,
                    "flat": True,
                    "outdoor_c": weather(q + i if hours == 24 else q),
                }
                for i in range(96)
            ]
            result = policy.plan(
                {},
                f,
                window,
                None,
                predictor=thermal,
                hours=hours,
                responses=_responses(),
            )
            if not q and hours == 24:
                mild = policy.plan({}, f, [window[0]] * 96, None, predictor=thermal)
                assert all(not s["change"] for s in mild["steps"])
                assert any(
                    s["change"].get("setpoint_c", 0) > 22 for s in result["steps"][8:14]
                )
            f["outdoor_c"] = weather(q)
            u.update(result["change"])
            actual = thermal({}, f, [u])
            u["room_c"] = actual["rooms_c"][0]
            discomfort += max(0, 21.7 - u["room_c"], u["room_c"] - 23) / 4
            energy += actual["power_w"] / 4000
        return discomfort, energy

    short, long = run(2), run(24)
    print("48h K.h, kWh", short, long)
    assert long[0] == 0 < short[0] and long[1] <= short[1]


def test_recorder_history(hass):
    now = 1800000000
    entity = "sensor.power"
    states = [
        SimpleNamespace(
            last_updated=datetime.fromtimestamp(t, UTC),
            state="0.45",
            attributes={"unit_of_measurement": "kW"},
        )
        for t in range(now - 3 * 86400, now - 86400 + 1, 300)
    ]
    rows = [
        {"start": t, "end": t + 300, "mean": 450} for t in range(now - 86400, now, 300)
    ]
    with (
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            return_value={entity: rows},
        ),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={entity: states},
        ),
    ):
        buckets = meter.recorder_quarters(hass, entity, now)
    assert len(buckets) == 288
    assert buckets[str(now - 3 * 86400)] == [450 * 900, 900]
    state = {"quarters": {str(now - 900): [123, 1]}}
    assert meter.merge_quarters(state, buckets) == 287
    assert meter.merge_quarters(state, buckets) == 0
    assert state["quarters"][str(now - 900)] == [123, 1]
    result = meter.forecast(state, {"ts": now, "power_w": 400}, {}, [], UTC)
    assert result["power_w"][96:] == [450] * 96


async def test_seed_once(hass):
    native = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(
            data={"power_sensor": "sensor.p", "units": []}, entry_id="test"
        ),
    )
    control = mpc.PredictiveControl(native, HomeAssistantHost(hass, native.entry))
    with patch.object(meter, "recorder_quarters", return_value={}) as read:
        await control.load()
        with patch(
            "homeassistant.components.recorder.get_instance", side_effect=KeyError
        ):
            await control.seed_profile(None)
        assert control.history == {}
        read.assert_not_called()
        with patch("homeassistant.components.recorder.get_instance", return_value=hass):
            await control.seed_profile(None)
        await hass.async_block_till_done()
        assert control.history == {}
        for _ in range(2):
            control.prepare(NOW, None, None, {}, False)
            await control.publish()
        read.assert_called_once()
        assert control.profile_seeded_quarters == 0


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_profile_after_setup(hass, fan_plant):
    entry, *_ = fan_plant
    meters(hass)
    now = int(dt_util.utcnow().timestamp() // 900) * 900
    rows = [
        {"start": t, "end": t + 300, "mean": 450}
        for t in range(now - 3 * 86400, now, 300)
    ]
    with (
        patch.object(hass.config, "components", hass.config.components | {"recorder"}),
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            return_value={"sensor.mpc_meter": rows},
        ) as read,
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={},
        ),
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        forecast = entry.runtime_data.mpc_forecast
        assert forecast["profile_seeded_quarters"] == 288
        assert forecast["sources"][96:] == ["profile"] * 96
        before = read.call_count
        await refresh(hass, entry)
        assert read.call_count == before


async def test_recorded_runs_come_from_the_recorder(hass):
    host = HomeAssistantHost(hass, SimpleNamespace(data={}, entry_id="test"))
    state = SimpleNamespace(
        last_updated=NOW,
        state="heat",
        attributes={"temperature": 24, "current_temperature": 23.5, "friendly_name": 1},
    )
    start, end = NOW.timestamp() - 3600, NOW.timestamp()
    with (
        patch("homeassistant.components.recorder.get_instance", return_value=hass),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            return_value={
                "sensor.p": [
                    {"start": start, "mean": 340.0},
                    {"start": start + 300, "mean": None},
                ]
            },
        ),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={"climate.a": [state]},
        ) as read,
    ):
        assert await host.recorded({"climate.a"}, start, end) == {
            "climate.a": [
                (
                    end,
                    "heat",
                    {
                        "temperature": 24,
                        "current_temperature": 23.5,
                        "fan_mode": None,
                        "hvac_action": None,
                    },
                )
            ]
        }
        assert await host.power_means("sensor.p", start, end) == [(start, 340.0)]
    assert read.call_args.args[1].timestamp() == start
    # Attribute-only reports carry the setpoint.
    assert read.call_args.kwargs["significant_changes_only"] is False


def test_recorder_gaps(hass):
    now = 1800000000
    entity = "sensor.meter"
    readings = [
        SimpleNamespace(
            last_updated=datetime.fromtimestamp(now - age, UTC),
            state="500",
            attributes={"unit_of_measurement": "W"},
        )
        for age in [1800, 900, 600]
    ]
    with (
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            return_value={},
        ),
        patch(
            "homeassistant.components.recorder.history.get_significant_states",
            return_value={entity: readings},
        ) as raw,
    ):
        assert meter.recorder_quarters(hass, entity, now) == {
            str(now - 900): [150000, 300]
        }

    assert raw.call_args.args[1].timestamp() == now - 3 * 86400


def test_slow_fine_tier_and_repeatable_extension(monkeypatch):
    units = [
        room(
            entity=f"climate.r{i}",
            options=[{"setpoint_c": 22.5}, {"setpoint_c": 21.5}, {"fan": 20}],
        )
        for i in range(5)
    ]
    current = frame(*units)
    clock = 0
    monkeypatch.setattr(policy, "monotonic", lambda: clock)

    def solve(hours, delay):
        def predict(state, f, actions):
            nonlocal clock
            clock += delay if f["ts"] < current["ts"] + 7200 else delay / 10
            return steady(state, f, actions)

        return policy.plan(
            {},
            current,
            [],
            None,
            predictor=predict,
            hours=hours,
            responses=_responses(),
        )

    reference = solve(2, 0)
    assert reference["evaluations"] == 576
    assert solve(2, 0.0016) == reference
    fast = solve(24, 0)
    assert fast["horizon_hours"] == 24
    for delay in (0.0016, 0.0001, 0.003):
        assert solve(24, delay) == fast


def test_confidence_uses_winning_fine_prefix(monkeypatch):
    def predict(state, f, actions):
        return {
            **steady(state, f, actions),
            "confidence": 0.9 if f["ts"] < 8200 else 0.1,
        }

    window = [{"price": 0.25, "solar_kw": 0, "outdoor_c": 5}] * 96

    def solve():
        return policy.plan({}, frame(room()), window, None, predictor=predict)

    assert solve()["confidence"] == 0.9
    monkeypatch.setattr(policy, "BUDGET_SECONDS", 0)
    assert solve()["confidence"] == 0.9


@pytest.mark.parametrize("covered,hours", [(7, None), (8, 2), (95, 2), (96, 24)])
def test_cost_horizon(covered, hours):
    window = [
        {"price": 0.25, "solar_kw": 0.2, "ranking_only": q >= covered}
        for q in range(96)
    ]
    result = policy.plan({}, frame(room()), window, 0.05, predictor=steady)
    assert result["horizon_hours"] == 24
    assert result["cost_horizon_h"] == hours
    if hours:
        assert result["cost_eur"] == pytest.approx((0.4 * 0.25 + 0.2 * 0.05) * hours)
    else:
        assert result["cost_eur"] is None


def test_extend_whole_fine_beam_and_hold(monkeypatch):
    extended = []
    moves = policy._moves

    def trace(path, initial, coarse=False):
        if coarse and len(path.steps) == policy.HORIZON:
            extended.append(path.steps)
        yield from moves(path, initial, coarse)

    monkeypatch.setattr(policy, "_moves", trace)
    current = frame(room(options=[{"fan": 20}, {"setpoint_c": 22.5}]))
    result = policy.plan(
        {}, current, [], None, predictor=steady, responses=_responses()
    )
    assert result["horizon_hours"] == 24
    assert len(extended) == policy.BEAM_WIDTH + 1
    assert ((None, {}),) * 8 in extended


def _slow_room(temp, gain, loss, extra_w):
    current = frame(
        room(
            room_c=temp,
            step_c=0.5,
            device_min_c=22,
            device_max_c=22.5,
            options=[{"setpoint_c": 22.5}],
        )
    )

    def predict(state, f, actions):
        boost = actions[0]["setpoint_c"] > 22
        cooling = loss + (0.08 if f["outdoor_c"] < 0 else 0)
        return {
            "rooms_c": [actions[0]["room_c"] + gain * boost - cooling],
            "power_w": 300 + extra_w * boost,
            "confidence": 0.9,
        }

    def solve(window, hours=24, responses=None):
        return policy.plan(
            {},
            current,
            window,
            None,
            hours=hours,
            predictor=predict,
            responses=responses,
        )

    return solve


def test_cold_night_changes_first_move():
    solve = _slow_room(21.95, 0.04, 0.02, 100)
    cold = [
        {
            "price": 0.3,
            "flat": True,
            "solar_kw": 0,
            "outdoor_c": -8 if 8 <= q < 24 else 8,
        }
        for q in range(96)
    ]
    assert solve(cold, 2)["change"] == solve([cold[0]] * 96)["change"] == {}
    day = solve(cold, responses=_responses())
    assert day["day_horizon"] == "control"
    assert day["change"] == {"setpoint_c": 22.5}
    assert min(t[0] for t in day["rooms_c"]) >= 21


def test_cheap_block_changes_first_move_across_speeds(monkeypatch):
    solve = _slow_room(22, 0.015, 0.005, 700)
    data = context()
    data["prices"] = [
        {
            "start": at(i * 60),
            "end": at((i + 1) * 60),
            "eur_per_kwh": 0.05 if i < 2 else 0.8,
        }
        for i in range(24)
    ]

    def window(enabled):
        return mpc._price_window(
            data, {"price_entity": "sensor.p", "economic_control": enabled}, NOW, {}
        )

    cheap = window(True)
    evidence = _responses()
    short = solve(cheap, 2, responses=evidence)
    assert (
        short["change"]
        == solve(cheap)["change"]
        == solve(window(False))["change"]
        == {}
    )
    day = solve(cheap, responses=evidence)
    assert day["day_horizon"] == "control"
    assert day["change"] == {"setpoint_c": 22.5}
    assert day["rooms_c"][0][0] > 22
    assert min(t[0] for t in day["rooms_c"]) >= 21
    for tick in (0.00001, 0.0005):
        clock = iter(i * tick for i in range(10000))
        monkeypatch.setattr(policy, "monotonic", lambda: next(clock))
        assert solve(cheap, responses=evidence) == day
    with monkeypatch.context() as cap:
        cap.setattr(policy, "MAX_EVALUATIONS", 50)
        for tick in (0.00001, 0.0005):
            clock = iter(i * tick for i in range(10000))
            capped = solve(cheap, responses=evidence)
            assert capped["horizon_fallback"] == "budget"
            assert capped["steps"] == short["steps"]
    monkeypatch.setattr(policy, "BUDGET_SECONDS", 0)
    fallback = solve(cheap, responses=evidence)
    assert fallback == {
        **short,
        "evaluations": fallback["evaluations"],
        "horizon_fallback": "budget",
        "day_horizon_reason": "budget",
    }


def test_flat_ranking_ignores_tariff_order():
    solve = _slow_room(22, 0.015, 0.005, 700)
    slots = [
        {"price": 0.05 if q < 8 else 0.8, "flat": True, "outdoor_c": 8, "solar_kw": 0}
        for q in range(96)
    ]
    assert solve(slots)["steps"] == solve(slots[::-1])["steps"]


@pytest.mark.parametrize(
    "error,reason",
    [
        ("room", "temperature_bias"),
        ("meter", "energy_bias"),
    ],
)
def test_day_gate_tracks_recent_measured_accuracy(error, reason):
    solve = _slow_room(21.95, 0.04, 0.02, 100)
    cold = [
        {
            "price": 0.3,
            "flat": True,
            "solar_kw": 0,
            "outdoor_c": -8 if 8 <= q < 24 else 8,
        }
        for q in range(96)
    ]
    short = solve(cold, 2)
    unpaired = _responses()
    unpaired["heating"][-1]["energy"] = None
    for history in (
        None,
        unpaired,
        _responses(count=95),
        _responses(now=1000 - 8 * 86400),
    ):
        day = solve(cold, responses=history)
        assert day["day_horizon"] == "forecast_only"
        assert day["day_horizon_reason"] == "insufficient_history"
        assert day["change"] == short["change"] == {}
        assert day["steps"][:8] == short["steps"]
        assert day["rooms_c"][:8] == short["rooms_c"]
        assert len(day["steps"]) == 30 and len(day["power_w"]) == 96
    history = _responses()
    metrics = response_score.summary(history)
    assert metrics["heating"]["mae"] == pytest.approx(0.04)
    assert metrics["setpoint"]["samples"] == metrics["fan"]["samples"] == 0
    active = solve(cold, responses=history)
    assert active["change"] == {"setpoint_c": 22.5}
    assert active["day_horizon"] == "control"
    assert active["day_horizon_samples"] == 96
    assert active["day_temperature_bias_k"] == pytest.approx(0)
    assert active["day_energy_bias_kwh"] == pytest.approx(0)
    for row in history["heating"]:
        temp = row["values"]["climate.living"]
        if error == "room":
            temp[1] -= 0.04
        else:
            row["energy"][1] += 0.02
    day = solve(cold, responses=history)
    assert day["day_horizon"] == "forecast_only"
    assert day["day_horizon_reason"] == reason
    if error == "room":
        assert day["day_temperature_bias_k"] == pytest.approx(-0.04)
    assert day["change"] == short["change"]
    assert solve(cold, responses=history) == day


@pytest.mark.parametrize("fan_plant", [PLANT], indirect=True)
async def test_live_day_gate_uses_latest_interval(hass, fan_plant, freezer):
    entry, *_ = fan_plant
    meters(hass)
    await refresh(hass, entry)
    controller = entry.runtime_data.native.mpc
    now = dt_util.utcnow().timestamp()
    controller.responses = _responses(now - 900, count=95)
    unit = room()
    measured = dict(
        origin={**frame(unit), "ts": now - 900},
        actions=[unit],
        deltas=[0.1],
        prediction=dict(rooms_c=[22.11], power_w=540),
        power_w=500,
    )
    with patch.object(mpc_learning, "observe", return_value=measured):
        await refresh(hass, entry)
        decision = entry.runtime_data.data[0]["mpc_decision"]
        assert decision["day_horizon"] == "control"
        assert decision["day_horizon_reason"] == "validated"
        freezer.tick(900)
        meters(hass)
        measured["origin"]["ts"] += 900
        measured["prediction"]["power_w"] = 5000
        await refresh(hass, entry)
        decision = entry.runtime_data.data[0]["mpc_decision"]
        assert decision["day_horizon"] == "forecast_only"
        assert decision["day_horizon_reason"] == "energy_bias"
        assert decision["day_worst_room"] == "climate.living"
        assert decision["day_worst_room_bias_k"] == decision["day_temperature_bias_k"]
        assert decision["day_horizon_samples"] == 97
        assert decision["day_energy_bias_kwh"] > 0.01
        assert abs(decision["day_temperature_bias_k"]) < 0.015
        assert entry.runtime_data.mpc_forecast["sources"][:96] == ["mpc"] * 96


def test_heating_gate_inclusive_thresholds_and_expiry():
    history = _responses(count=97)
    for row in history["heating"]:
        temp = row["values"]["climate.living"]
        temp[1] = temp[0] + 0.015
        row["energy"][1] = row["energy"][0] - 0.01
    report = response_score.day_accuracy(history, 1000)
    assert report["day_horizon_samples"] == 97
    assert report["day_horizon_reason"] == "validated"
    history["heating"].pop(0)
    assert (
        response_score.day_accuracy(history, 1000)["day_horizon_reason"] == "validated"
    )
    assert (
        response_score.day_accuracy(history, 1000 + 7 * 86400)["day_horizon_reason"]
        == "insufficient_history"
    )


@pytest.mark.parametrize("seed", range(20))
def test_quantised_steady_heating_opens_at_96_quarters(seed):
    """Replay the review simulation with a 0.1 K thermometer and noisy power."""
    rng = Random(seed)
    rows = []
    state = {"heating": rows}
    temp, power = 21.93, 500.0
    for quarter in range(96):
        change = rng.gauss(0, 0.02)
        predicted = change + rng.gauss(0, 0.01)
        new_temp = temp + change
        new_power = max(0, power + rng.gauss(0, 60))
        predicted_power = new_power + rng.gauss(0, 60)
        now = 1800000000 + quarter * 900
        measured = round(new_temp, 1) - round(temp, 1)
        rows.append(
            dict(
                end=now,
                values={"t": [measured, predicted, 0.0]},
                direction=None,
                energy=[new_power / 4000, predicted_power / 4000, power / 4000],
            )
        )
        temp, power = new_temp, new_power
        if quarter == 94:
            assert (
                response_score.day_accuracy(state, now)["day_horizon_reason"]
                == "insufficient_history"
            )
    assert response_score.summary(state)["heating"]["skill_pct"] < 0
    assert response_score.day_accuracy(state, now)["day_horizon_reason"] == "validated"


@pytest.mark.parametrize("bias", [-0.04, 0.04])
@pytest.mark.parametrize("opposite", [False, True])
def test_room_bias_cannot_be_diluted_or_cancelled(bias, opposite):
    history = _responses()
    for i, row in enumerate(history["heating"]):
        if i >= 72:
            row["values"]["a"] = [0, bias, 0]
            if opposite:
                row["values"]["b"] = [0, -bias, 0]
    report = response_score.day_accuracy(history, 1000)
    assert abs(report["day_temperature_bias_k"]) < 0.015
    assert report["day_horizon_reason"] == "temperature_bias"
    assert report["day_worst_room"] == "a"
    assert report["day_worst_room_bias_k"] == bias
    history["heating"][72]["values"] = {"climate.living": [0, 0, 0]}
    assert (
        response_score.day_accuracy(history, 1000)["day_horizon_reason"] == "validated"
    )


def test_pooled_bias_without_any_room_at_24_quarters():
    history = _responses(count=100)
    for i, row in enumerate(history["heating"]):
        row["values"] = {f"t{i % 5}": [0.0, 0.2, 0.0]}
    report = response_score.day_accuracy(history, 1000)
    assert report["day_worst_room"] is None
    assert report["day_temperature_bias_k"] == 0.2
    assert report["day_horizon_reason"] == "temperature_bias"


@pytest.mark.parametrize(
    "regular_bias,expected",
    [(0.0, "validated"), (0.01, "temperature_bias")],
)
def test_sparse_room_contributes_to_pooled_bias(regular_bias, expected):
    history = _responses(count=100)
    for i, row in enumerate(history["heating"]):
        row["values"] = {"regular": [0.0, regular_bias, 0.0]}
        if i % 10 == 0:
            row["values"]["sparse"] = [0.0, 0.08, 0.0]
    report = response_score.day_accuracy(history, 1000)
    assert report["day_worst_room"] == "regular"
    assert report["day_temperature_bias_k"] == pytest.approx(
        (100 * regular_bias + 10 * 0.08) / 110
    )
    assert report["day_horizon_reason"] == expected
