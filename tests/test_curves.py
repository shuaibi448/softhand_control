from hls_fixtures import FixtureHand, fixture_config
import copy
import time

import numpy as np
import pytest

from gesture_hand.config import CHANNELS, defaults, load, save, validate
from gesture_hand.controller import Controller
from gesture_hand.mapping import Observation, servo_targets


def curved_profile(start=100, end=900, points=None):
    cfg = defaults()
    cfg["channels"]["index"].update(enabled=True, open_delta=start, closed_delta=end,
                                     human_open=.1, human_closed=.7,
                                     curve_points=points if points is not None else [{"ratio": .5, "delta": 300}])
    return cfg


@pytest.mark.parametrize("ratio,expected", [(0., 100), (.25, 200), (.5, 300), (.75, 600), (1., 900), (-1., 100), (2., 900)])
def test_piecewise_curve_uses_knots_and_clips_input(ratio, expected):
    cfg = validate(curved_profile())
    assert servo_targets(dict.fromkeys(CHANNELS, ratio), cfg) == {"index": expected}


def test_decreasing_curve_and_flat_segments_never_overshoot():
    cfg = validate(curved_profile(800, -200, [{"ratio": .25, "delta": 700}, {"ratio": .5, "delta": 700}]))
    targets = [servo_targets(dict.fromkeys(CHANNELS, float(u)), cfg)["index"] for u in np.linspace(0, 1, 101)]
    assert targets[0] == 800 and targets[-1] == -200
    assert all(-200 <= target <= 800 for target in targets)
    assert all(a >= b for a, b in zip(targets, targets[1:]))
    assert servo_targets(dict.fromkeys(CHANNELS, .375), cfg)["index"] == 700


@pytest.mark.parametrize("points", [
    None, {}, [{"ratio": 0., "delta": 100}], [{"ratio": 1., "delta": 900}],
    [{"ratio": .5, "delta": float("nan")}], [{"ratio": float("inf"), "delta": 300}],
    [{"ratio": True, "delta": 300}], [{"ratio": .5, "delta": True}],
    [{"ratio": .5, "delta": 300.5}], [{"ratio": .5, "delta": 99}],
    [{"ratio": .5, "delta": 901}], [{"ratio": .5, "delta": 8001}],
    [{"ratio": .5}], [{"ratio": .5, "delta": 300, "unknown": 1}],
    [{"ratio": .5, "delta": 300}, {"ratio": .5, "delta": 500}],
    [{"ratio": .7, "delta": 500}, {"ratio": .3, "delta": 300}],
    [{"ratio": .3, "delta": 500}, {"ratio": .7, "delta": 300}],
    [{"ratio": (i + 1) / 18, "delta": 100 + 40 * i} for i in range(17)],
])
def test_invalid_curve_rejected_even_on_disabled_channel(points):
    cfg = curved_profile()
    cfg["channels"]["index"].update(enabled=False, curve_points=points)
    with pytest.raises(ValueError):
        validate(cfg)


@pytest.mark.parametrize("end", [None, 100])
def test_curve_requires_two_distinct_measured_endpoints(end):
    with pytest.raises(ValueError, match="端点"):
        validate(curved_profile(100, end))


def test_old_profile_stays_linear_and_is_not_modified():
    cfg = curved_profile(points=[])
    for item in cfg["channels"].values():
        item.pop("curve_points")
    before = copy.deepcopy(cfg)
    validated = validate(cfg)
    assert cfg == before
    assert servo_targets(dict.fromkeys(CHANNELS, .5), cfg) == {"index": 500}
    assert validated["channels"]["index"]["curve_points"] == []


def test_curve_save_and_load_preserve_points_but_never_confirmation(tmp_path):
    cfg = curved_profile()
    cfg["endpoints_confirmed"] = True
    path = tmp_path / "profile.json"
    save(cfg, path)
    loaded = load(path)
    assert loaded["channels"]["index"]["curve_points"] == [{"ratio": .5, "delta": 300}]
    assert not loaded["endpoints_confirmed"]
    cfg["channels"]["index"]["curve_points"][0]["delta"] = 600
    assert loaded["channels"]["index"]["curve_points"][0]["delta"] == 300




def test_simulated_controller_sends_curve_target_through_existing_limiter(monkeypatch):
    monkeypatch.setattr("gesture_hand.controller.Project10Hand", FixtureHand)
    cfg = curved_profile()
    cfg["max_delta_per_second"] = 1000.
    controller = Controller(cfg)
    controller.close()
    controller.thread.join(2)
    assert not controller.thread.is_alive()
    controller.stop_event.clear()
    try:
        controller.handle("connect", (False, "TEST"))
        controller.config = fixture_config(cfg)
        controller.offer(Observation(time.monotonic(), True, dict.fromkeys(CHANNELS, .5), hand="Right"))
        controller.arm()
        controller.limiter.last_time -= .2
        now = time.monotonic()
        controller.tick(now)
        assert controller.targets["index"] == 250
        assert controller.backend.commands[-1]["index"] <= 201
        # Stay beyond the 10 Hz boundary: binary floats can make +.1 slightly short.
        controller.tick(now + .11)
        assert controller.backend.commands[-1]["index"] == 250
        controller.pause()
        count = len(controller.backend.commands)
        controller.tick(now + .2)
        assert len(controller.backend.commands) == count
    finally:
        controller.close()
        controller.backend.disconnect()
