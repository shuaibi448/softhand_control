from hls_fixtures import FixtureHand, fixture_config
import copy
import json

import numpy as np
import pytest

from gesture_hand.config import CHANNELS, defaults, validate, load, save, vision_settings
from gesture_hand.mapping import Observation, Planner, SlewLimiter, bend_features, normalize, servo_targets


def observation(t, value=.5, gesture="Closed_Fist", **kw):
    return Observation(t, True, dict.fromkeys(CHANNELS, value), gesture, .9, "Right", **kw)


def test_unconfigured_project_is_preview_only():
    cfg = defaults()
    assert validate(cfg) == cfg
    with pytest.raises(ValueError):
        validate(cfg, for_live=True)
    assert servo_targets(dict.fromkeys(CHANNELS, 1.), cfg) == {}


@pytest.mark.parametrize("key,value", [("speed", 61), ("speed", True), ("send_hz", 0), ("alpha", float("nan")),
                                       ("stale_seconds", -1), ("max_delta_per_second", float("inf")), ("width", 1.5)])
def test_invalid_config_rejected(key, value):
    cfg = defaults()
    cfg[key] = value
    with pytest.raises(ValueError):
        validate(cfg)


def test_simulated_defaults_do_not_change_saved_hardware_profile():
    original = defaults()
    before = copy.deepcopy(original)
    cfg = fixture_config(original)
    assert original == before
    assert all(c["enabled"] for c in cfg["channels"].values())
    assert cfg["endpoints_confirmed"]


def test_reverse_direction_normalization_and_servo_mapping():
    cfg = fixture_config(defaults())
    item = cfg["channels"]["index"]
    item.update(human_open=.8, human_closed=.2, open_delta=100, closed_delta=-500)
    raw = dict.fromkeys(CHANNELS, .5)
    norm = normalize(raw, cfg)
    assert norm["index"] == pytest.approx(.5)
    assert servo_targets(norm, cfg)["index"] == -200
    raw["index"] = 1.
    assert normalize(raw, cfg)["index"] == 0.


def test_live_follow_requires_human_endpoint_separation():
    cfg = fixture_config(defaults())
    cfg["channels"]["index"]["human_closed"] = .01
    with pytest.raises(ValueError, match="差太小"):
        validate(cfg, for_live=True)
    cfg["mode"] = "gesture"
    assert validate(cfg, for_live=True)


def test_offset_limits_file_overrides_envelope(tmp_path, monkeypatch):
    import gesture_hand.config as config_module
    monkeypatch.setattr(config_module, "ENVELOPE_PATH", tmp_path / "offset_limits.json")
    # Shipped state: missing file → guard OFF, only the global ±20000 applies.
    assert config_module._load_envelope() == (False, config_module.DEFAULT_LIMITS)
    # New format, guard ON: re-measured travel replaces the vendor table.
    (tmp_path / "offset_limits.json").write_text(json.dumps({
        "enabled": True,
        "limits": {"middle": 11972, "bogus": 500}}), encoding="utf-8")
    enabled, limits = config_module._load_envelope()
    assert enabled is True
    assert limits["middle"] == 11972                    # user re-measured travel
    assert limits["ring"] == 8500 and limits["index"] == 8000   # omitted channels use defaults
    assert "bogus" not in limits
    monkeypatch.setattr(config_module, "LIMITS", limits)
    cfg = defaults()
    cfg["channels"]["middle"]["closed_delta"] = 11972
    validate(cfg)                                        # rejected before the override
    cfg["channels"]["middle"]["closed_delta"] = 11973
    with pytest.raises(ValueError, match="11972"):
        validate(cfg)
    # Same table, guard OFF: endpoints are bounded by ±POSITION_LIMIT only.
    (tmp_path / "offset_limits.json").write_text(json.dumps({"enabled": False, "limits": {"middle": 11972}}),
                                                 encoding="utf-8")
    enabled, _ = config_module._load_envelope()
    assert enabled is False
    monkeypatch.setattr(config_module, "LIMITS", {n: config_module.POSITION_LIMIT for n in config_module.CHANNELS})
    cfg["channels"]["middle"]["closed_delta"] = 14334   # operator's measured travel
    validate(cfg)
    cfg["channels"]["middle"]["closed_delta"] = 20001
    with pytest.raises(ValueError, match="20000"):
        validate(cfg)
    # Legacy flat table (pre-switch file) keeps the guard ON for backwards compatibility.
    (tmp_path / "offset_limits.json").write_text(json.dumps({"middle": 11972}), encoding="utf-8")
    assert config_module._load_envelope() == (True, {**config_module.DEFAULT_LIMITS, "middle": 11972})


@pytest.mark.parametrize("contents", ['{"enabled":', '{"enabled":"true"}', '[]',
                                      '{"limits":{"index":400}}', '{"enabled":true,"limits":[]}',
                                      '{"index":"x"}', '{"ring":99999}', '{"ring":0.5}'])
def test_corrupt_envelope_blocks_serial_connection(tmp_path, monkeypatch, contents):
    from threading import RLock
    from unittest.mock import Mock
    from gesture_hand import config, robot
    path = tmp_path / "offset_limits.json"
    path.write_text(contents, encoding="utf8")
    monkeypatch.setattr(config, "ENVELOPE_PATH", path)
    hand = robot.Project10Hand()
    core = Mock(SERVO_LOCK=RLock(), base_positions=dict.fromkeys(CHANNELS, 0))
    core.connect_serial.return_value = (True, "")
    monkeypatch.setattr(hand, "_load", lambda: core)
    with pytest.raises(ValueError, match="offset_limits.json"):
        hand.connect("FAKE")
    core.connect_serial.assert_not_called()


def test_corrupt_startup_envelope_allows_offline_work_only(tmp_path, monkeypatch):
    import runpy
    from pathlib import Path
    from gesture_hand import config
    path = tmp_path / 'offset_limits.json'
    path.write_text('{', encoding='utf8')
    read_text = Path.read_text
    def read_at_startup(self, **kwargs):
        return read_text(path if self == config.ENVELOPE_PATH else self, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read_at_startup)
    loaded = runpy.run_path(config.__file__, run_name='gesture_hand._test_config')
    assert loaded['validate'](loaded['defaults']()) == loaded['defaults']()
    assert 'offset_limits.json' in loaded['ENVELOPE_ERROR']
    with pytest.raises(ValueError, match='offset_limits.json'):
        loaded['check_connection_envelope']()


def test_live_error_distinguishes_channels_from_endpoint_confirmation():
    # All channels off: the message must not blame the endpoint confirmation.
    with pytest.raises(ValueError, match="尚未启用任何通道"):
        validate(defaults(), for_live=True)
    # Channels on but confirmation missing: the message must name the fix.
    cfg = fixture_config(defaults())
    cfg["endpoints_confirmed"] = False
    with pytest.raises(ValueError, match="端点核对未确认"):
        validate(cfg, for_live=True)


def test_source_envelope_follows_guard_switch(monkeypatch):
    import gesture_hand.config as config_module
    monkeypatch.setattr(config_module, "LIMITS", dict.fromkeys(CHANNELS, config_module.POSITION_LIMIT))
    cfg = fixture_config(defaults())
    test_limits = dict(config_module.DEFAULT_LIMITS, index=4000)
    cfg["channels"]["index"]["closed_delta"] = test_limits["index"] + 1
    # Guard off: only the global bound applies.
    validate(cfg)
    cfg["channels"]["index"]["closed_delta"] = 20001
    with pytest.raises(ValueError):
        validate(cfg)
    monkeypatch.setattr(config_module, "LIMITS", test_limits)
    cfg["channels"]["index"]["closed_delta"] = test_limits["index"]
    validate(cfg)
    cfg["channels"]["index"]["closed_delta"] += 1
    with pytest.raises(ValueError, match=str(test_limits["index"])):
        validate(cfg)


def test_config_save_preserves_previous_file(tmp_path):
    path = tmp_path / "profile.json"
    cfg = defaults()
    save(cfg, path)
    before = path.read_bytes()
    cfg["speed"] = 40
    save(cfg, path)
    assert load(path)["speed"] == 40
    backups = list(tmp_path.glob("profile.bak-*.json"))
    assert len(backups) == 1 and backups[0].read_bytes() == before


def test_bend_features_are_rotation_and_translation_invariant():
    rng = np.random.default_rng(16)
    points = rng.uniform(.1, 1., (21, 3))
    rotation = np.array([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])
    a = bend_features(points)
    b = bend_features(points @ rotation.T * 3 + 7)
    assert a == pytest.approx(b)
    assert all(0 <= v <= 1 for v in a.values())


@pytest.mark.parametrize("points", [np.zeros((21, 3)), np.zeros((17, 3)), np.full((21, 3), np.nan)])
def test_invalid_landmarks_do_not_produce_motion(points):
    with pytest.raises(ValueError):
        bend_features(points)


def test_smoothing_resets_after_loss_and_new_hand():
    planner = Planner(defaults())
    planner.update(observation(1, 0.))
    planner.update(Observation(1.1, False))
    values, _ = planner.update(observation(1.2, 1.))
    assert values["index"] == 1.


def test_gesture_requires_time_and_confidence_and_stops_on_unknown():
    cfg = defaults()
    cfg["mode"] = "gesture"
    planner = Planner(cfg)
    assert planner.update(observation(1.))[0] is None
    values, stable = planner.update(observation(1.4))
    assert stable == "Closed_Fist" and values["index"] == 1.
    assert planner.update(observation(1.5, gesture="None"))[0] is None
    assert planner.update(observation(1.6))[0] is None


def test_rate_limiter_cannot_catch_up_after_long_pause():
    limiter = SlewLimiter({"index": 0}, 300, 0)
    assert limiter.update({"index": 1000}, .1) == {"index": 30}
    assert limiter.update({"index": 1000}, 100) == {"index": 90}
    assert limiter.update({"index": -1000}, 100.1)["index"] == 60


def test_nonfinite_input_rejected():
    cfg = fixture_config(defaults())
    raw = dict.fromkeys(CHANNELS, .5)
    raw["index"] = float("nan")
    with pytest.raises(ValueError):
        normalize(raw, cfg)
    with pytest.raises(ValueError):
        servo_targets(raw, cfg)


@pytest.mark.parametrize("camera,width,height,label,expected", [
    ("0", "640", "480", "任意单手", {"camera": 0, "width": 640, "height": 480, "hand": "Any"}),
    ("2", "1280", "720", "左手", {"camera": 2, "width": 1280, "height": 720, "hand": "Left"}),
])
def test_vision_settings_cover_only_vision_fields(camera, width, height, label, expected):
    assert vision_settings(camera, width, height, label) == expected


@pytest.mark.parametrize("camera,width,height,label", [
    ("abc", "640", "480", "任意单手"), (None, "640", "480", "任意单手"),
    ("31", "640", "480", "任意单手"), ("0", "99", "480", "任意单手"),
    ("0", "640", "1.5", "任意单手"), ("0", "640", "480", "双手"),
])
def test_vision_settings_reject_bad_values(camera, width, height, label):
    with pytest.raises(ValueError):
        vision_settings(camera, width, height, label)
