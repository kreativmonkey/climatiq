"""Pure economics, no HA, network or actuator access."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.economy import economy


def payload(**changes):
    unit = {
        "room_c": 20.4,
        "min_c": 20,
        "max_c": 22,
        "forecast_30_c": 20.2,
        "forecast_60_c": 19.9,
        "power_kw": 2,
        "loss_k_h": 0.5,
    }
    unit.update(changes)
    return {
        "slots": [{"price": 0.3, "outdoor_c": 5, "solar_kw": 0} for _ in range(8)],
        "export_eur_kwh": 0.08,
        "units": [unit],
    }


def decision(data):
    before = copy.deepcopy(data)
    result = economy(data)
    assert data == before
    assert set(result) == {"decisions"}
    result = result["decisions"][0]
    assert set(result) == {
        "action",
        "reason",
        "due_minutes",
        "cost_now_eur",
        "cost_later_eur",
        "extra_kwh",
        "saving_eur",
    }
    json.dumps(result, allow_nan=False)
    return result


def test_fixed_price_waits_and_variable_advances():
    data = payload()
    result = decision(data)
    assert result["action"] == "wait"
    assert result["extra_kwh"] > 0
    assert result["saving_eur"] < 0
    data["slots"][0]["price"] = 0.05
    result = decision(data)
    assert result["action"] == "advance"
    assert result["due_minutes"] == 60
    assert result["cost_later_eur"] == pytest.approx(0.15)


def test_surplus_export_and_load_cap():
    data = payload()
    data["slots"][0]["solar_kw"] = 2
    result = decision(data)
    assert result["action"] == "advance"
    data["slots"][0]["solar_kw"] = 100
    assert decision(data) == result
    data["export_eur_kwh"] = 0.5
    assert decision(data)["action"] == "wait"
    data["export_eur_kwh"] = None
    assert decision(data)["reason"] == "missing_export_price"


def test_weather_proxy_and_negative_prices():
    data = payload()
    data["slots"][0]["outdoor_c"] = 18
    data["slots"][4]["outdoor_c"] = -15
    result = decision(data)
    assert result["action"] == "advance"
    assert result["extra_kwh"] < 0
    data = payload()
    for row in data["slots"]:
        row["price"] = -0.5
    assert decision(data)["action"] == "wait"
    data["slots"][4]["price"] = 0.3
    assert decision(data)["action"] == "advance"


def test_missing_power_normalized_and_missing_loss_estimated():
    data = payload(power_kw=None)
    data["slots"][0]["price"] = 0.01
    result = decision(data)
    assert result["reason"] == "normalized_power"
    assert result["cost_later_eur"] == pytest.approx(0.075)
    assert result["action"] == "hold"
    data = payload(loss_k_h=None)
    data["slots"][0]["price"] = 0.01
    result = decision(data)
    assert result["action"] == "advance"
    assert result["reason"] == "economic_estimated_loss"
    assert result["extra_kwh"] > 0


def test_diagnostic_loss_without_forecast_never_advances():
    data = payload(forecast_30_c=None, forecast_60_c=None)
    data["slots"][0]["price"] = -1
    result = decision(data)
    assert result["reason"] == "diagnostic_need"
    assert result["due_minutes"] == 60
    assert result["cost_now_eur"] is not None
    assert (
        decision(
            payload(room_c=20.8, loss_k_h=0.5, forecast_30_c=None, forecast_60_c=None)
        )["due_minutes"]
        == 105
    )
    assert (
        decision(
            payload(room_c=20.9, loss_k_h=0.5, forecast_30_c=None, forecast_60_c=None)
        )["reason"]
        == "need_beyond_horizon"
    )


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"room_c": None}, "missing_room"),
        ({"room_c": 19}, "outside_comfort"),
        ({"room_c": 23}, "outside_comfort"),
        ({"min_c": 24}, "implausible_comfort"),
        ({"forecast_60_c": 15}, "implausible_forecast"),
        (
            {"forecast_30_c": None, "forecast_60_c": None, "loss_k_h": None},
            "missing_need_evidence",
        ),
        ({"forecast_30_c": 20.3, "forecast_60_c": 20.1}, "no_forecast_need"),
        ({"power_kw": 0}, "implausible_load"),
    ],
)
def test_hold_guards(changes, reason):
    assert decision(payload(**changes))["reason"] == reason


def test_midpoint_empty_slots_missing_weather_and_forecast30():
    data = payload(room_c=21, forecast_30_c=20, forecast_60_c=19.8)
    assert decision(data)["reason"] == "midpoint_guard"
    data = payload(forecast_30_c=20)
    assert decision(data)["due_minutes"] == 30
    data["slots"] = []
    assert decision(data)["reason"] == "missing_slots"
    data = payload()
    data["slots"][0]["outdoor_c"] = None
    assert decision(data)["reason"] == "missing_weather"


@pytest.mark.parametrize("bad", [None, True, float("nan"), float("inf"), "0.3", 100])
def test_invalid_prices_reject(bad):
    data = payload()
    data["slots"][0]["price"] = bad
    with pytest.raises(ValueError):
        economy(data)


def test_exact_schema_all_units_validated_and_bounds():
    data = payload()
    data["units"].append({**data["units"][0], "extra": 1})
    with pytest.raises(ValueError):
        economy(data)
    for key, value in (
        ("units", []),
        ("units", [payload()["units"][0]] * 257),
        ("slots", payload()["slots"] + [{}]),
        ("extra", 1),
    ):
        data = payload()
        data[key] = value
        with pytest.raises(ValueError):
            economy(data)


def test_docker_style_import_and_exact_advance_times():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import economy; assert callable(economy.economy)",
        ],
        cwd=Path(__file__).resolve().parents[1] / "app",
        check=True,
        capture_output=True,
        timeout=10,
    )
    for due, forecast in ((30, 20), (60, 20.2)):
        data = payload(forecast_30_c=forecast)
        data["slots"][0]["price"] = 0.01
        result = decision(data)
        assert result["action"] == "advance"
        assert result["due_minutes"] == due
