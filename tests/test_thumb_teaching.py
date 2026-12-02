import csv
import json
import math
import threading
import time
from collections import deque
from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import pytest

from gesture_hand import config
from gesture_hand.controller import Controller, SessionRecorder
from gesture_hand.mapping import Observation, Planner, bend_features, normalize, servo_targets
from gesture_hand.thumb import check_root_teaching, palm_thumb_direction, root_fraction
from gesture_hand.ui import Backend


def direction(degrees):
    angle = math.radians(degrees)
    return (math.cos(angle), math.sin(angle), 0.)


def profile():
    cfg = config.defaults()
    cfg.update(mode="follow", endpoints_confirmed=True, alpha=1.)
    root = cfg["channels"]["thumb_root"]
    root.update(enabled=True, open_delta=-80, closed_delta=120,
                palm_directions={"human_open": direction(0), "human_closed": direction(60)})
    return cfg


def observation(angle):
    return Observation(time.monotonic(), True, dict.fromkeys(config.CHANNELS, .3),
                       hand="Right", source="camera",
                       thumb_direction=None if angle is None else direction(angle))


def palm():
    p = np.zeros((21, 3))
    for base, x in ((5, 2), (9, 0), (13, -1), (17, -2)):
        p[base:base+4] = [(x, y, 0) for y in range(3, 7)]
    p[1:5] = [(1, .5, 0), (2, 1.5, .4), (3, 2.5, .8), (4, 3.5, 1.2)]
    return p


def test_root_in_palm_frame_survives_rotation_translation_scale_and_mirror():
    p = palm()
    root = palm_thumb_direction(p, "Right")
    rotation = np.array([[0, 0, 1], [1, 0, 0], [0, 1, 0]])
    assert palm_thumb_direction(4*p @ rotation + [7, -2, 5], "Right") == pytest.approx(root)
    assert palm_thumb_direction(p * [-1, 1, 1], "Left") == pytest.approx(root)
    p[5] = p[17]
    assert palm_thumb_direction(p, "Right") is None


def test_tip_mid_and_root_have_separate_observables():
    p = palm()
    initial = bend_features(p)
    root = palm_thumb_direction(p, "Right")
    p[4] = p[3] + [0, -1, 0]
    flex_tip = bend_features(p)
    assert flex_tip["thumb_tip"] > initial["thumb_tip"] + .2
    assert flex_tip["thumb_mid"] == pytest.approx(initial["thumb_mid"])
    assert palm_thumb_direction(p, "Right") == pytest.approx(root)
    p[3:5] = p[2] + np.array([[0, 0, 1], [0, 0, 2]])
    assert bend_features(p)["thumb_mid"] > initial["thumb_mid"] + .2
    assert bend_features(p)["thumb_tip"] == pytest.approx(initial["thumb_tip"], abs=1e-7)
    p[7:9] += [1, 0, 2]
    assert palm_thumb_direction(p, "Right") == pytest.approx(root)
    p[2:5] += [0, .8, .3]
    assert not np.allclose(palm_thumb_direction(p, "Right"), root)


@pytest.mark.parametrize("angle,ratio", [(-15, 0), (0, 0), (30, .5), (60, 1), (75, 1)])
def test_taught_root_maps_to_measured_increasing_steps(angle, ratio):
    cfg = config.validate(profile(), for_live=True)
    values, _ = Planner(cfg).update(observation(angle))
    assert values["thumb_root"] == pytest.approx(ratio)
    assert servo_targets(values, cfg)["thumb_root"] == round(-80 + 200*ratio)


def test_old_root_mapping_and_partial_draft(tmp_path):
    cfg = profile()
    root = cfg["channels"]["thumb_root"]
    del root["palm_directions"]
    root.update(human_open=.2, human_closed=.6, open_delta=90, closed_delta=-60)
    assert normalize(observation(None).features, config.validate(cfg, for_live=True))["thumb_root"] == pytest.approx(.25)
    root.update(palm_directions={"human_open": direction(0)}, closed_delta=None)
    path = tmp_path / "mapping.json"
    config.save(cfg, path)
    assert len(config.load(path)["channels"]["thumb_root"]["palm_directions"]) == 1
    assert "thumb_root" not in Planner(cfg).update(observation(60))[0]
    root.update(closed_delta=120)
    with pytest.raises(ValueError, match="分别示教"):
        config.validate(cfg, for_live=True)
    root.update(closed_delta=60)
    with pytest.raises(ValueError, match="大于 A"):
        config.validate(cfg)


def test_recorded_direction_and_root_curve_reproduce_target(tmp_path, monkeypatch):
    monkeypatch.setattr("gesture_hand.controller.ROOT", tmp_path)
    cfg = profile()
    cfg["channels"]["thumb_root"]["curve_points"] = [{"ratio": .5, "delta": -10}]
    sample = observation(30)
    values, _ = Planner(cfg).update(sample)
    targets = servo_targets(values, cfg)
    recorder = SessionRecorder()
    folder = recorder.start(cfg, {}, cfg)
    try:
        recorder.write(sample, targets, "预览")
        recorder.write(observation(None), {}, "根部不可见")
    finally:
        recorder.close()
    with (folder / "observations.csv").open(encoding="utf-8-sig", newline="") as handle:
        first, lost = csv.DictReader(handle)
    pose = tuple(float(first[f"thumb_dir_{axis}"]) for axis in "xyz")
    saved = json.loads((folder / "config.json").read_text(encoding="utf8"))
    ratio = root_fraction(pose, saved["channels"]["thumb_root"]["palm_directions"])
    assert float(first["bend_thumb_root"]) == sample.features["thumb_root"]
    assert servo_targets({"thumb_root": ratio}, saved)["thumb_root"] == int(first["target_thumb_root"]) == -10
    assert all(lost[f"thumb_dir_{axis}"] == "" for axis in "xyz")


def test_capture_root_validates_pair_hold_and_does_not_contaminate_finger_capture():
    backend = Backend.__new__(Backend)
    backend.controller, backend.config_data = Mock(), config.defaults()
    backend.preview_running, backend._obs_lock, backend.events = True, threading.Lock(), deque()
    def fill(angles, **fields):
        now = time.monotonic() - .90
        backend.history = deque(replace(observation(angle), captured=now + i*.10, **fields)
                                for i, angle in enumerate(angles))
    fill([0]*9)
    a = backend.capture_human("human_open", "thumb_root")["thumb_root"]
    fill([2]*9)
    with pytest.raises(ValueError, match="方向差不足"):
        backend.capture_human("human_closed", "thumb_root", a)
    fill([0, 25]*4 + [0])
    with pytest.raises(ValueError, match="摆动"):
        backend.capture_human("human_closed", "thumb_root", a)
    fill([None]*9)
    with pytest.raises(ValueError, match="未读清"):
        backend.capture_human("human_closed", "thumb_root", a)
    assert set(backend.capture_human("human_closed")) == {"index", "middle", "ring"}
    assert backend.capture_human("human_closed", "thumb_mid") == {"thumb_mid": .3}
    assert backend.capture_human("human_closed", "thumb_tip") == {"thumb_tip": .3}
    for name in ("thumb_mid", "thumb_tip"):
        with pytest.raises(ValueError, match="单独弯曲本节"):
            backend.capture_human("human_closed", name, .31)
    fill([50]*9)
    b = backend.capture_human("human_closed", "thumb_root", a)["thumb_root"]
    assert root_fraction(direction(25), {"human_open": a, "human_closed": b}) == pytest.approx(.5)
    fill([50]*9, simulated=True, source="video")
    with pytest.raises(ValueError, match="真实相机"):
        backend.capture_human("human_closed", "thumb_root")


def test_missing_direction_pauses_active_root_and_leaves_other_modes_usable():
    controller = Controller(profile())
    try:
        controller.close()
        controller.thread.join(2)
        assert not controller.thread.is_alive()
        obs = observation(20)
        assert controller.live_input(obs, obs.captured)
        controller.offer(obs)
        controller.armed = True
        missing = observation(None)
        controller.offer(missing)
        assert not controller.armed and "根部方向" in controller.status
        # Changing camera quality cannot re-arm a paused controller.
        controller.offer(observation(20))
        assert not controller.armed
        controller.config["mode"] = "gesture"
        assert controller.live_input(missing, missing.captured)
        controller.config["mode"] = "follow"
        controller.config["channels"]["thumb_root"]["enabled"] = False
        assert controller.live_input(missing, missing.captured)
    finally:
        controller.close()


@pytest.mark.parametrize("poses", [
    {"human_open": [1., 1., 1.]}, {"human_open": [float("nan"), 0., 0.]},
    {"human_open": direction(15), "human_closed": direction(20)},
])
def test_malformed_or_indistinguishable_root_poses_rejected(poses):
    with pytest.raises(ValueError):
        check_root_teaching(poses)
