"""Metered plant power, quarter-hour alignment and the HA entity contract."""

from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climatiq.coordinator import ClimatIQCoordinator
from custom_components.climatiq.mpc_forecast import HORIZON, forecast, observe_power


def frame(at, watts):
    return {"ts": at, "power_w": watts}


def test_first_partial_slot_and_uncovered_tail():
    now = datetime(2026, 12, 16, 11, 12, tzinfo=UTC).timestamp()
    result = forecast({}, frame(now, 732), {"power_w": [350, 800]}, [], UTC)
    assert result["start"] == "2026-12-16T11:00:00+00:00"
    assert result["generated_at"] == "2026-12-16T11:12:00+00:00"
    assert result["power_w"][:3] == [350, (12 * 350 + 3 * 800) / 15, None]
    assert len(result["power_w"]) == len(result["sources"]) == HORIZON
    assert result["sources"][:3] == ["mpc", "mpc", None]
    assert forecast({}, frame(now, 0), {}, [], UTC)["power_w"][:2] == [0, None]
    assert forecast({}, frame(now, 0), {}, [], UTC)["sources"][0] == "persistence"


@pytest.mark.parametrize("bad", [None, float("nan"), -5, True])
def test_missing_meter_is_unknown_and_old_observations_cannot_rewind(bad):
    state = {}
    assert forecast(state, frame(12000, bad), {}, [], UTC) == {}
    assert forecast(state, frame(11999, 500), {}, [], UTC) == {}
    assert state["sample"][0] == 12000


def test_profile_uses_elapsed_meter_power_and_combines_with_plan():
    # Local 08:15 is an hour later in UTC after the clocks change in Berlin.
    berlin = ZoneInfo("Europe/Berlin")
    history = {}
    for day in (22, 23):
        at = datetime(2026, 10, day, 8, 15, tzinfo=berlin).timestamp()
        for offset, watts in ((0, 1000), (225, 100), (525, 100), (900, 0)):
            observe_power(history, frame(at + offset, watts))
    now = datetime(2026, 10, 26, 8, 5, tzinfo=berlin).timestamp()
    result = forecast(history, frame(now, 600), {"power_w": [400]}, [], berlin)
    profile_w = (1000 * 225 + 100 * 675) / 900
    assert result["power_w"][:3] == [
        400,
        round((400 * 5 + profile_w * 10) / 15, 1),
        None,
    ]
    assert result["sources"][:3] == ["mpc", "mpc+profile", None]
    assert result["power_w"][97] == profile_w
    assert result["sources"][97] == "profile"
    no_meter = {"ts": now + 600, "power_w": None, "power_fresh": False}
    profile_only = forecast(history, no_meter, {}, [], berlin)
    assert profile_only["power_w"][0] == profile_w
    assert profile_only["sources"][0] == "profile"


def test_old_power_is_neither_a_training_value_nor_a_nowcast():
    history = {}
    observe_power(history, frame(900, 730))
    old_power = {"ts": 1200, "power_w": 730, "power_fresh": False}
    assert forecast(history, old_power, {}, [], UTC) == {}
    assert "quarters" not in history
    assert (
        forecast(history, old_power, {"power_w": [500]}, [], UTC)["power_w"][0] == 500
    )


def test_gaps_do_not_train_standby_or_heating():
    state = {}
    for day in (1, 2):
        at = datetime(2026, 12, day, 0, 0, tzinfo=UTC).timestamp()
        observe_power(state, frame(at, 1000))
        observe_power(state, frame(at + 1200, 0))
    now = datetime(2026, 12, 3, 0, 0, tzinfo=UTC).timestamp()
    assert forecast(state, frame(now, 500), {}, [], UTC)["sources"][:2] == [
        "persistence",
        None,
    ]


async def test_forecast_registered_with_mpc_and_coordinator_updates(
    hass, enable_custom_integrations
):
    config = MockConfigEntry(
        domain="climatiq",
        title="Example",
        data={
            "name": "Example",
            "url": "http://backend",
            "mpc_control": True,
            "outdoor_temperature": None,
            "outdoor_humidity": None,
            "units": [
                {
                    "climate": "climate.example",
                    "temperature": None,
                    "min_c": 20,
                    "max_c": 23,
                }
            ],
        },
    )
    config.add_to_hass(hass)
    with (
        patch.object(ClimatIQCoordinator, "mpc_forecast", {}, create=True),
        patch(
            "custom_components.climatiq.coordinator.assess",
            return_value=(["within"], None),
        ),
    ):
        assert await hass.config_entries.async_setup(config.entry_id)
        await hass.async_block_till_done()
        entity_id = er.async_get(hass).async_get_entity_id(
            "sensor", "climatiq", f"{config.entry_id}_monitor_consumption_forecast"
        )
        assert hass.states.get(entity_id).state == "unavailable"
        coordinator = config.runtime_data
        coordinator.mpc_forecast = forecast({}, frame(1800000000, 125), {}, [], UTC)
        coordinator.async_update_listeners()
        live = hass.states.get(entity_id)
        assert float(live.state) == 125
        assert live.attributes["unit_of_measurement"] == "W"
        assert live.attributes["power_w"][1] is None
        coordinator.mpc_forecast = {}
        coordinator.async_update_listeners()
        assert hass.states.get(entity_id).state == "unavailable"


def test_malformed_quarter_is_skipped(caplog):
    history = {"quarters": {"900": [360000, 900], "1800": [12], "bad": [None, 900]}}
    result = forecast(history, frame(2711, 400), {}, [], UTC)
    assert result["power_w"][0] == 400
    assert history["quarters"] == {"900": [360000, 900]}
    assert "quarter" in caplog.text


@pytest.mark.parametrize(
    ("field", "bad"), [("trim_day", {}), ("quarters", []), ("sample", [None, 370])]
)
def test_bad_profile_field_recovers_in_place(field, bad, caplog):
    history = {"quarters": {"900": [360000, 900]}, field: bad}
    assert forecast(history, frame(2711, 400), {}, [], UTC)["power_w"][0] == 400
    assert field in caplog.text
    assert forecast(history, frame(2948, 420), {}, [], UTC)["power_w"][0] == 420
    assert history["trim_day"] == 0
    assert history["quarters"]["2700"] == [400 * 237, 237]
    if field != "quarters":
        assert history["quarters"]["900"] == [360000, 900]
