"""Explicit fan labels and existing local feedback schema, without HA I/O."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.climatiq.fan_levels import next_level, quiet_feedback

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
ENTRY = SimpleNamespace(data={"units": [{"climate": "climate.room"}]})


def report(kind="too_loud", at=NOW, **extra):
    return {
        "climate": "climate.room",
        "feedback": kind,
        "at": at.isoformat(),
        "confirmed": True,
        **extra,
    }


def test_adjacent_sorted_and_original_label():
    modes = ["Auto", "100%", " 50 % ", "25%", "Silent", "unknown"]
    assert next_level(modes, "25%", 75) == " 50 % "
    assert next_level(modes, " 50 % ", 100) == "100%"
    assert next_level(modes, "25%", 49) is None
    assert next_level(modes, "100%", 100) is None


def test_decimal_percentages_no_inference():
    assert next_level(["1%", "12.5%", "50%"], "1%", 12.5) == "12.5%"
    assert next_level(["low", "medium", "high"], "low", 100) is None
    assert next_level(["25%", "50%"], "25 %", 100) is None


@pytest.mark.parametrize(
    "label",
    [
        True,
        False,
        None,
        25,
        50.0,
        "0%",
        "101%",
        "-1%",
        "1e1%",
        "50",
        "Auto",
        "50% auto",
        "nan%",
        "５０%",
    ],
)
def test_invalid_current_and_modes(label):
    assert next_level([label, "100%"], label, 100) is None
    assert next_level(["25%", label, "75%"], "25%", 100) == "75%"


@pytest.mark.parametrize(
    "ceiling",
    [True, False, None, "100", "100%", float("inf"), float("nan"), 0, 101, 10**400],
)
def test_invalid_ceiling(ceiling):
    assert next_level(["25%", "50%"], "25%", ceiling) is None


@pytest.mark.parametrize(
    "modes",
    [
        None,
        "25%",
        {"25%": 1},
        ["25%", "25%", "50%"],
        ["25%", "025%", "50%"],
        ["25%", "50%", "50.0%", "75%"],
    ],
)
def test_ambiguous_or_invalid_modes(modes):
    assert next_level(modes, "25%", 100) is None


@pytest.mark.parametrize("kind", ["too_loud", "draft"])
@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize(
    "age", [timedelta(0), timedelta(hours=23, minutes=59), timedelta(hours=24)]
)
def test_recent_complaint_blocks(kind, confirmed, age):
    assert quiet_feedback(
        ENTRY,
        "climate.room",
        NOW,
        records=[report(kind, NOW - age, confirmed=confirmed)],
    )


@pytest.mark.parametrize(
    "record",
    [
        report(at=NOW - timedelta(hours=24, microseconds=1)),
        report(at=NOW + timedelta(microseconds=1)),
        report("too_cold"),
        report("comfortable"),
        report("too_warm"),
        report(climate="climate.other"),
        report(at=NOW.replace(tzinfo=None)),
        {**report(), "at": "bad"},
        {**report(), "at": None},
        {},
    ],
)
def test_unrelated_or_invalid_evidence(record):
    assert not quiet_feedback(ENTRY, "climate.room", NOW, records=[record])


def test_comfortable_does_not_clear_and_offsets_are_absolute():
    local = NOW.astimezone(timezone(timedelta(hours=2)))
    records = [report(at=local - timedelta(hours=2)), report("comfortable")]
    assert quiet_feedback(ENTRY, "climate.room", NOW, records=records)
    assert not quiet_feedback(ENTRY, "climate.room", NOW, records=[])


@pytest.mark.parametrize("records", [None, {}, "bad", [None]])
def test_missing_or_invalid_storage_fails_closed(records):
    assert quiet_feedback(ENTRY, "climate.room", NOW, records=records)


def test_unknown_room_and_bad_clock():
    assert quiet_feedback(ENTRY, "climate.other", NOW, records=[])
    for now in (None, NOW.replace(tzinfo=None)):
        with pytest.raises(ValueError):
            quiet_feedback(ENTRY, "climate.room", now, records=[])


def test_ha_config_entry_and_stable_climate_identity():
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain="climatiq",
        data={
            "units": [
                {"climate": "climate.other", "slot": 0},
                {"climate": "climate.room", "slot": 7},
            ]
        },
    )
    records = [
        {**report(), "id": "synthetic", "room_c": None, "min_c": 20, "max_c": 22}
    ]
    assert quiet_feedback(entry, "climate.room", NOW, records=records)
    assert not quiet_feedback(entry, "climate.other", NOW, records=records)


def test_device_quiet_floor_and_aliases():
    from custom_components.climatiq.fan_levels import lowest_level

    modes = ["silent", "60%", "20%", " 40 %"]
    assert lowest_level(modes, 40, 60) == " 40 %"
    assert lowest_level([*modes, "40%"], 40, 60) is None
    assert lowest_level(modes, 21, 39) is None
