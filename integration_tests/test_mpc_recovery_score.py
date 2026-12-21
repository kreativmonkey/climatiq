from importlib import import_module
from pathlib import Path
from types import ModuleType
import sys

package = ModuleType("_recovery_tests")
package.__path__ = [str(Path(__file__).parents[1] / "custom_components/climatiq/core")]
sys.modules[package.__name__] = package
recovery_score = import_module("_recovery_tests.recovery_score")


def test_recovery_scores_once_per_shared_probe():
    state = {}
    units = [dict(entity=e, temperature="room", room_c=19, reported_ts=0)
             for e in ("a", "b")]
    frame = dict(ts=0, outdoor_c=0, units=units)
    profile = {"room": dict(loss_per_h=0.1, recovery_k_h=4, confidence=0.8)}

    def result(reason, mode="away"):
        return [dict(entity=e, occupancy_plan=dict(reason=reason, mode=mode,
                    home_min_c=20)) for e in ("a", "b")]

    recovery_score.observe(state, frame, {}, result("limited_setback"), profile)
    frame["ts"] = 60
    for unit in units:
        unit["reported_ts"] = 60
    recovery_score.observe(state, frame, {}, result("recover_now"), profile)
    assert recovery_score.summary(state)["pending"] == 1
    frame["ts"] = 1260
    for unit in units:
        unit.update(room_c=20, reported_ts=1260)
    recovery_score.observe(state, frame, {}, result("recover_now"), profile)
    report = recovery_score.summary(state)
    assert report["samples"] == 1
    assert report["pending"] == 0
    assert report["mae"] == abs(report["bias"])
    assert report["zones"]["room"]["last"]["actual_minutes"] == 20
