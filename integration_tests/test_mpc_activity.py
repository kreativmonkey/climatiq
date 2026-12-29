"""The comfort target follows the usual use of a room, inside its range."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
import random
from zoneinfo import ZoneInfo

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
import pytest

from custom_components.climatiq.core import activity, mpc_policy, run_response
from custom_components.climatiq.diagnostics import async_get_config_entry_diagnostics
from integration_tests.test_mpc_run_control import A, B, NOW, Host, Rig

BERLIN = ZoneInfo("Europe/Berlin")
END = NOW.timestamp()
SENSOR = "binary_sensor.presence"


def presence(days=10, used=range(8, 23), zone=UTC, seed=1):
    """On for part of each used hour, off otherwise."""
    rng, rows = random.Random(seed), []
    day = datetime.fromtimestamp(END, zone).replace(hour=0, minute=0) - timedelta(
        days=days
    )
    rows.append((day.timestamp(), "off", {}))
    for d in range(days + 1):
        for hour in used:
            at = (day + timedelta(days=d)).replace(hour=hour).timestamp()
            if at + 3600 <= END:
                start = at + rng.randint(0, 1200)
                rows += [(start, "on", {}), (start + 1500, "off", {})]
    return rows


def at(hour):
    return datetime(2026, 12, 27, hour, 30, tzinfo=UTC)


def test_the_empty_night_and_the_used_day_are_learned():
    shares = activity.learn([presence()], END, UTC)
    assert shares[3] == 0 and shares[15] == 1
    night, day = (activity.shift(shares, at(h), 21.5, 23) for h in (3, 15))
    assert night == pytest.approx(-0.375) and day == 0
    # Ready an hour before it is needed, and never raised.
    assert activity.shift(shares, at(7), 21.5, 23) == day
    assert activity.shift(shares, at(6), 21.5, 23) == night


def test_hours_are_local():
    shares = activity.learn([presence(zone=BERLIN)], END, BERLIN)
    assert shares[8] == 1 and shares[7] == 0 and shares[22] == 1 and shares[23] == 0


@pytest.mark.parametrize("state", ["on", "off", "unavailable"])
def test_a_hanging_sensor_shows_no_pattern(state):
    stuck = [(END - 12 * 86400, state, {})]
    assert activity.learn([stuck], END, UTC) is None
    # Nor does it hide the pattern of a working one.
    assert activity.learn([stuck, presence()], END, UTC) == activity.learn(
        [presence()], END, UTC
    )


def test_too_few_days_teach_nothing():
    assert activity.learn([presence(days=2)], END, UTC) is None
    assert activity.learn([[]], END, UTC) is None
    assert activity.learn([], END, UTC) is None


def test_passing_through_is_no_use():
    rows = [(END - 10 * 86400, "off", {})]
    for d in range(10):
        ts = END - 10 * 86400 + d * 86400 + 3600
        rows += [(ts, "on", {}), (ts + 60, "off", {})]
    assert activity.learn([rows], END, UTC) is None


class Recorder(Host):
    def __init__(self):
        super().__init__()
        self.past, self.tasks, self.reads = {SENSOR: presence()}, [], 0

    async def recorded(self, entities, start, end):
        self.reads += 1
        if self.past is None:
            raise RuntimeError("no recorder")
        return {e: self.past.get(e, []) for e in entities}

    def task(self, work, name):
        self.tasks.append(work)


async def rig_with(host=None):
    rig = Rig(host or Recorder())
    rig.native.units[0]["activity"] = [SENSOR]
    await rig.mpc.load()
    return rig


def target(rig):
    return [u["target_c"] for u in rig.mpc.reference_frame["units"]]


async def test_the_planner_aims_lower_in_usually_empty_hours():
    rig = await rig_with()
    await rig.mpc.learn_activity()
    seen = {}
    for hour in (3, 15):
        rig.host.clock = at(hour)
        await rig.step(22.2, 24, 340, minutes=0)
        seen[hour] = target(rig)
    assert seen[3][0] == pytest.approx(21.875) and seen[15][0] == 22.25
    # The other room has no sensor and keeps its middle.
    assert seen[3][1] == seen[15][1] == 22.25
    use = rig.mpc.diagnostics["room_use"]
    assert use[A]["status"] == "active" and use[A]["used_share"] == 1
    assert B not in use


async def test_a_failed_sensor_or_recorder_keeps_what_was_learned():
    rig = await rig_with()
    await rig.mpc.learn_activity()
    known = deepcopy(rig.mpc.activity)
    for past in (None, {}, {SENSOR: [(END - 86400, "unavailable", {})]}):
        rig.host.past = past
        await rig.mpc.learn_activity()
        assert rig.mpc.activity == known
    await rig.step(22.2, 24, 340)
    await rig.mpc.save()
    json.dumps(rig.host.stores["mpc"].data)
    again = await rig_with(rig.host)
    assert again.mpc.activity == known


async def test_removing_the_sensor_returns_to_the_middle():
    rig = await rig_with()
    await rig.mpc.learn_activity()
    del rig.native.units[0]["activity"]
    rig.host.clock = at(3)
    await rig.step(22.2, 24, 340, minutes=0)
    assert target(rig)[0] == 22.25 and rig.mpc.diagnostics["room_use"] == {}


async def test_the_pattern_is_read_again_once_a_day():
    rig = await rig_with()
    await rig.mpc.learn_activity()
    await rig.step(22.2, 24, 340)
    assert rig.host.tasks == []
    rig.host.clock += timedelta(days=1)
    await rig.step(22.2, 24, 340)
    await rig.step(22.2, 24, 340)
    assert len(rig.host.tasks) == 1
    await rig.host.tasks.pop()
    assert rig.host.reads == 2


@pytest.mark.parametrize(
    "broken",
    [
        {A: {}},
        {A: {"sources": [SENSOR], "shares": [2] * 24}},
        {A: {"sources": [SENSOR], "shares": [0] * 24}},
        [],
        "x",
    ],
)
def test_damaged_storage_is_dropped(broken):
    assert activity.restore(broken) == {}


async def test_config_flow_takes_several_presence_sensors(
    hass, enable_custom_integrations, aioclient_mock
):
    url = "http://local-climatiq:8099"
    hass.states.async_set("climate.one", "heat", {"current_temperature": 21})
    hass.states.async_set(
        "sensor.room",
        "21",
        {"device_class": "temperature", "unit_of_measurement": "°C"},
    )
    hass.states.async_set(SENSOR, "off", {"device_class": "occupancy"})
    aioclient_mock.get(url + "/v1/health", json={"service": "climatiq", "api": 1})
    aioclient_mock.post(
        url + "/v1/assess", json={"comfort": ["within"], "defrost_per_hour": None}
    )
    result = await hass.config_entries.flow.async_init(
        "climatiq", context={"source": config_entries.SOURCE_USER}
    )
    flow = result["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow, {"url": url, "name": "Test", "climate": ["climate.one"]}
    )
    limits = {"min_c": 20, "max_c": 23, "temperature": "sensor.room"}
    result = await hass.config_entries.flow.async_configure(
        flow, {**limits, "activity": ["binary_sensor.unknown"]}
    )
    assert result["errors"] == {"activity": "invalid_activity"}
    result = await hass.config_entries.flow.async_configure(
        flow, {**limits, "activity": [SENSOR]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data["units"][0]["activity"] == [SENSOR]
    entry = result["result"]
    report = await async_get_config_entry_diagnostics(hass, entry)
    source = next(v for v in report["sources"].values() if v["state"] is None)
    assert source["reported_s_ago"] is None
    assert "binary_sensor.presence" not in json.dumps(report, default=str)


@pytest.mark.parametrize("silent", range(1, 14))
def test_a_sensor_that_stopped_at_off_never_teaches_a_worse_pattern(silent):
    good = activity.learn([presence()], END, UTC)
    stop = END - silent * 86400
    rows = [r for r in presence(days=13) if r[0] < stop]
    rows.append((stop, "off", {}))
    shares = activity.learn([rows], END, UTC)
    if shares:
        for hour in range(24):
            now, before = (
                activity.shift(s, at(hour), 21.5, 23) for s in (shares, good)
            )
            assert now == pytest.approx(before, abs=0.1)


def test_a_room_used_once_has_no_usual_hours():
    ts = END - 5 * 86400
    rows = [(END - 14 * 86400, "off", {}), (ts, "on", {}), (ts + 600, "off", {})]
    assert activity.learn([rows], END, UTC) is None


async def test_other_sensors_start_without_the_old_pattern():
    rig = await rig_with()
    await rig.mpc.learn_activity()
    rig.native.units[0]["activity"] = ["binary_sensor.new"]
    await rig.mpc.learn_activity()
    rig.host.clock = at(3)
    await rig.step(22.2, 24, 340, minutes=0)
    assert target(rig)[0] == 22.25
    assert rig.mpc.diagnostics["room_use"][A] == {"status": "collecting"}


async def test_the_planners_know_the_coming_target():
    rig = await rig_with()
    await rig.mpc.learn_activity()
    rig.host.clock = at(5)
    await rig.step(22.2, 24, 340, minutes=0)
    unit = rig.mpc.reference_frame["units"][0]
    now = rig.host.clock.timestamp()
    assert mpc_policy.target_at(unit, now) == pytest.approx(21.875)
    # One hour before the first used one, at 07:00.
    assert mpc_policy.target_at(unit, now + 5399) == pytest.approx(21.875)
    assert mpc_policy.target_at(unit, now + 5400) == 22.25
    model = {"rest_kw": 0.3}
    seen = []

    def discomfort(_room, _unit, target):
        seen.append(target)
        return 0.0

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(run_response, "_discomfort", discomfort)
        patch.setattr(run_response, "_step", lambda _m, state, *_: state)
        patch.setattr(run_response, "_branches", lambda _o: (1, 22, 0, 0, 0, 22, 0, 0))
        run_response.plan(
            model,
            {"offset_k": 1, "outdoor_c": 8},
            unit,
            24,
            [],
            lambda *_: 0.3,
            [1.0] * 6 + [2.0] * 6,
        )
    assert seen == [1.0] * 12 + [2.0] * 12
