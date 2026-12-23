"""Known-answer heating-head selections using synthetic observations."""

import pytest

from custom_components.climatiq.core.selection import Room, Stats, choose


def room(**changes):
    return Room(
        **{
            "now_c": 22.0,
            "min_c": 21.0,
            "max_c": 23.0,
            "rate": 0.0,
            "can_stop": True,
            "can_restart": False,
            "sensor": "",
            **changes,
        }
    )


def test_overheat_and_restart_do_not_need_power():
    assert choose([room(now_c=23.5)], 1, {}, explore=False) == (0, "overheat")
    rooms = [room(now_c=21.2, rate=-0.6, can_restart=True)]
    assert choose(rooms, 0, {}, explore=False) == (0, "restart")
    rooms = [room(now_c=20.9, rate=None, can_restart=True)]
    assert choose(rooms, 0, {}, explore=False) == (0, "restart")


def test_actuation_guards_and_rising_room():
    rooms = [room(now_c=23.5, can_stop=False)]
    assert choose(rooms, 1, {}, explore=True) is None
    rooms = [room(now_c=21.2, rate=-0.6)]
    assert choose(rooms, 0, {}, explore=True) is None
    rooms = [room(now_c=20.9, rate=0.1, can_restart=True)]
    assert choose(rooms, 0, {}, explore=True) == (0, "restart")
    # Reaching the lower limit in exactly 30 minutes is fast enough to wait.
    rooms = [room(now_c=20.9, rate=0.2, can_restart=True)]
    assert choose(rooms, 0, {}, explore=True) is None
    rooms = [room(now_c=20.9, rate=0.6, can_restart=True)]
    assert choose(rooms, 0, {}, explore=True) is None


def test_restart_takes_priority_over_overheat():
    rooms = [
        room(now_c=23.5),
        room(now_c=21.2, rate=-0.6, can_restart=True),
    ]
    assert choose(rooms, 1, {}, explore=True) == (1, "restart")


def test_shared_sensor_requires_compatible_bounds():
    rooms = [
        room(now_c=23.5, sensor="common"),
        room(now_c=23.5, max_c=24.0, sensor="common"),
    ]
    assert choose(rooms, 1, {}, explore=False) is None
    rooms = [
        room(now_c=21.2, rate=-0.6, can_restart=True, sensor="common"),
        room(now_c=21.2, min_c=19.0, max_c=21.0, sensor="common"),
    ]
    assert choose(rooms, 2, {}, explore=False) is None


def test_trial_requires_power_multiple_heads_and_permission():
    rooms = [room(), room()]
    assert choose(rooms, 3, {}, explore=True) is None
    history = {3: Stats(30, 500, (0.0, 0.0))}
    assert choose(rooms, 3, history, explore=False) is None
    assert choose(rooms, 3, history, explore=True) == (0, "trial")
    assert choose([room()], 1, {1: Stats(30, 500, (0.0,))}, explore=True) is None


@pytest.mark.parametrize(
    "unsafe_room",
    [
        room(now_c=21.5, can_stop=False),
        room(now_c=21.8, rate=-0.6, can_stop=False),
        room(now_c=22.9, rate=0.3, can_stop=False),
        room(rate=None, can_stop=False),
    ],
)
def test_trial_reserve_covers_other_rooms(unsafe_room):
    history = {3: Stats(30, 500, (0.0, 0.0))}
    assert choose([room(), unsafe_room], 3, history, explore=True) is None


@pytest.mark.parametrize("minutes", [10, 30])
def test_adverse_drift_in_unchanged_room_vetoes_candidate(minutes):
    history = {
        3: Stats(30, 500, (0.0, 0.0)),
        2: Stats(minutes, 250, (0.0, -2.0)),
        1: Stats(30, 400, (-0.2, -0.3)),
    }
    assert choose([room(), room()], 3, history, explore=True) == (1, "saving")
    del history[1]
    rooms = [room(), room(can_stop=False)]
    assert choose(rooms, 3, history, explore=True) is None


def test_saving_requires_measurable_difference_and_beats_trial():
    history = {
        3: Stats(30, 500, (0.0, 0.0)),
        2: Stats(30, 480, (0.0, 0.0)),
    }
    assert choose([room(), room()], 3, history, explore=True) == (1, "trial")
    history[2] = Stats(30, 460, (0.0, 0.0))
    assert choose([room(), room()], 3, history, explore=True) == (0, "saving")


def test_overheat_stop_respects_learned_floor_risk_in_other_room():
    rooms = [room(now_c=23.5), room(now_c=21.2, can_stop=False)]
    assert choose(rooms, 3, {}, explore=True) == (0, "overheat")
    history = {2: Stats(10, None, (0.0, -0.6))}
    assert choose(rooms, 3, history, explore=True) is None


def test_matched_baseline_cooling_limits_exploration_and_savings():
    rooms = [room(), room(can_stop=False)]
    history = {3: Stats(30, 500, (0.0, -1.6))}
    assert choose(rooms, 3, history, explore=True) is None
    history[2] = Stats(30, 400, (0.0, 0.0))
    assert choose(rooms, 3, history, explore=True) is None


def test_predictive_restart_avoids_floor_breach_during_warmup_lag():
    def simulate(predictive):
        temperature = 21.2
        requested_at = None
        degree_minutes = 0.0
        for minute in range(40):
            if requested_at is None:
                if predictive:
                    request = choose(
                        [room(now_c=temperature, rate=-0.6, can_restart=True)],
                        0,
                        {},
                        explore=False,
                    ) == (0, "restart")
                else:
                    request = temperature <= 21.0
                if request:
                    requested_at = minute
            heating = requested_at is not None and minute >= requested_at + 12
            temperature += (1.2 if heating else -0.6) / 60
            degree_minutes += max(21.0 - temperature, 0.0)
        return requested_at, degree_minutes

    assert simulate(predictive=True) == (0, 0.0)
    late_start, late_deficit = simulate(predictive=False)
    assert late_start >= 20
    assert late_deficit > 0


def test_savings_protect_floor_over_full_learned_cooldown():
    history = {
        3: Stats(120, 500, (0.0, 0.0)),
        1: Stats(120, 250, (0.0, -0.7)),
    }
    assert choose([room(), room()], 3, history, explore=False) is None
    rooms = [room(), room(now_c=22.8)]
    assert choose(rooms, 3, history, explore=False) == (1, "saving")


def test_unknown_or_brief_safe_trial_requires_modeled_cooling_reserve():
    rooms = [room(can_stop=False), room(now_c=21.8)]
    history = {3: Stats(30, 500, (0.0, 0.0))}
    assert choose(rooms, 3, history, explore=True) is None
    history[1] = Stats(10, None, (0.0, 0.0))
    assert choose(rooms, 3, history, explore=True) is None


def test_brief_failed_trial_blocks_repeat_after_partial_recovery():
    rooms = [room(can_stop=False), room(now_c=22.2)]
    history = {3: Stats(30, 500, (0.0, 0.0))}
    assert choose(rooms, 3, history, explore=True) == (1, "trial")
    history[1] = Stats(10, None, (0.0, -0.6))
    assert choose(rooms, 3, history, explore=True) is None


def test_owned_cold_room_can_restart_with_flat_or_weakly_positive_drift():
    rooms = [room(now_c=20.9, rate=0.03, can_restart=True)]
    assert choose(rooms, 0, {}, explore=False) == (0, "restart")


def test_last_head_trials_require_passive_observations_and_baseline():
    rooms = [room(now_c=22.5, needs_passive=True)]
    history = {1: Stats(30, 500, (0.0,))}
    assert choose(rooms, 1, history, explore=True) == (0, "thermal_trial")
    assert choose(rooms, 1, history, explore=False) is None
    assert choose([room(now_c=22.5)], 1, history, explore=True) is None
    assert choose(rooms, 1, {}, explore=True) is None


def test_last_head_trial_uses_projected_reserve_in_all_rooms():
    rooms = [room(now_c=22.5, needs_passive=True), room(now_c=22.2, can_stop=False)]
    history = {1: Stats(30, 500, (0.0, 0.0))}
    assert choose(rooms, 1, history, explore=True) is None


@pytest.mark.parametrize(
    "candidate",
    [Stats(30, 495, (0.0,)), Stats(10, None, (-0.6,))],
)
def test_last_head_trial_respects_power_and_cooldown_vetoes(candidate):
    rooms = [room(now_c=22.5, needs_passive=True)]
    history = {1: Stats(30, 500, (0.0,)), 0: candidate}
    assert choose(rooms, 1, history, explore=True) is None


def test_multihead_trials_prefer_passive_data_unless_peer_shares_sensor():
    history = {3: Stats(30, 500, (0.0, 0.0))}
    rooms = [room(sensor="shared"), room(sensor="separate", needs_passive=True)]
    assert choose(rooms, 3, history, explore=True) == (1, "thermal_trial")
    rooms[1] = room(sensor="shared", needs_passive=True)
    assert choose(rooms, 3, history, explore=True) == (0, "trial")


def test_savings_take_precedence_over_passive_trial():
    rooms = [room(), room(needs_passive=True)]
    history = {3: Stats(30, 500, (0.0, 0.0)), 2: Stats(30, 400, (0.0, 0.0))}
    assert choose(rooms, 3, history, explore=True) == (0, "saving")
