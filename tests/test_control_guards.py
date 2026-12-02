from hls_fixtures import FixtureHand, fixture_config
"""Regression coverage for stop/read races and connection-scoped confirmation.

All I/O is fake. Execute the vendor's actual motion function with fake globals,
so its second read and final packet boundary are covered without a serial port.
"""
import ast
import json
import threading
import time
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gesture_hand import config as settings
from gesture_hand.controller import Controller
from gesture_hand.mapping import Observation
from gesture_hand.robot import Project10Hand
from gesture_hand.ui import Backend


@pytest.fixture
def controller():
    c = Controller(settings.defaults())
    c.close()
    c.thread.join(2)
    assert not c.thread.is_alive()
    c.stop_event.clear()
    yield c
    c.recorder.close()


def observation(**changes):
    fields = dict(captured=time.monotonic(), valid=True,
                  features=dict.fromkeys(settings.CHANNELS, .9), hand="Right")
    fields.update(changes)
    return Observation(**fields)


@pytest.fixture
def real_adapter():
    path = settings.ROOT / "vendor/project10/control_core.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "move_to_absolute_positions")
    sync = Mock()
    sync.addParam.return_value = True
    sync.txPacket.return_value = 0
    namespace = dict(
        SERVO_LOCK=threading.RLock(), portHandler=SimpleNamespace(is_open=True),
        resolve_speed=lambda *_: 45,
        read_all_servo_pos=Mock(return_value=dict.fromkeys(settings.CHANNELS, 0)),
        SERVO_CONFIG=settings.SERVO_IDS, POSITION_LIMIT=20000,
        get_offset_limit=lambda _: (-9000, 9000, False),
        check_offset_limit=lambda *_: (True, ""), groupSyncWrite=sync,
        build_sync_write_packet=lambda *_: b"FAKE", COMM_SUCCESS=0,
        packetHandler=Mock(), print=lambda *_: None)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    adapter = Project10Hand()
    adapter.connected = True
    adapter.base = dict.fromkeys(settings.CHANNELS, 0)
    adapter.core = SimpleNamespace(**namespace)
    return adapter


def arm_fake_live(c, adapter):
    c.backend, c.connected = adapter, True
    c.config = fixture_config(settings.defaults())
    c.offer(observation())
    c.arm()
    c.limiter.last_time -= .1
    adapter.core.read_all_servo_pos.reset_mock()


@pytest.mark.parametrize("read_number", [1, 2])
@pytest.mark.parametrize("action", ["pause", "emergency_stop", "disconnect", "close", "configure"])
def test_stop_during_either_feedback_read_prevents_packet(controller, real_adapter, read_number, action):
    c, adapter = controller, real_adapter
    arm_fake_live(c, adapter)
    previous_sent = c.last_sent.copy()
    count = 0

    def read():
        nonlocal count
        count += 1
        if count == read_number:
            if action == "disconnect":
                c.request("disconnect")
            elif action == "configure":
                c.request("configure", settings.defaults())
            else:
                getattr(c, action)()
        return dict.fromkeys(settings.CHANNELS, 0)

    adapter.core.read_all_servo_pos.side_effect = read
    c.tick(time.monotonic())
    adapter.core.groupSyncWrite.txPacket.assert_not_called()
    assert not c.armed
    assert c.last_sent == previous_sent


def test_stop_after_packet_assembly_prevents_write(controller, real_adapter):
    arm_fake_live(controller, real_adapter)
    real_adapter.core.groupSyncWrite.addParam.side_effect = lambda *_: (controller.pause() or True)
    controller.tick(time.monotonic())
    real_adapter.core.groupSyncWrite.txPacket.assert_not_called()


@pytest.mark.parametrize("invalid", ["lost", "stale", "other_hand", "replay"])
def test_input_invalidated_during_read_prevents_packet(controller, real_adapter, invalid):
    arm_fake_live(controller, real_adapter)
    fields = {"lost": dict(valid=False), "stale": dict(captured=time.monotonic() - 2),
              "other_hand": dict(hand="Left"), "replay": dict(simulated=True)}[invalid]
    real_adapter.core.read_all_servo_pos.side_effect = lambda: (
        controller.offer(observation(**fields)) or dict.fromkeys(settings.CHANNELS, 0))
    controller.tick(time.monotonic())
    real_adapter.core.groupSyncWrite.txPacket.assert_not_called()
    assert not controller.armed


@pytest.mark.parametrize("read_number", [1, 2])
@pytest.mark.parametrize("failure", ["empty", "partial", "exception"])
def test_either_feedback_failure_prevents_packet(real_adapter, read_number, failure):
    full = dict.fromkeys(settings.CHANNELS, 0)
    broken = {} if failure == "empty" else {"index": 0}
    if failure == "exception":
        broken = RuntimeError("fake communication failure")
    real_adapter.core.read_all_servo_pos.side_effect = [full] * (read_number - 1) + [broken]
    with pytest.raises(RuntimeError):
        real_adapter.move({"index": 20}, 45)
    real_adapter.core.groupSyncWrite.txPacket.assert_not_called()


def test_valid_live_motion_still_sends(controller, real_adapter):
    arm_fake_live(controller, real_adapter)
    controller.tick(time.monotonic())
    real_adapter.core.groupSyncWrite.txPacket.assert_called_once()
    assert controller.last_sent["index"] > 0


def test_pause_from_ui_thread_during_blocked_read(controller, real_adapter):
    arm_fake_live(controller, real_adapter)
    entered, release = threading.Event(), threading.Event()
    errors = []

    def blocked_read():
        entered.set()
        assert release.wait(2), "test feedback was never released"
        return dict.fromkeys(settings.CHANNELS, 0)

    def tick():
        try:
            controller.tick(time.monotonic())
        except Exception as exc:
            errors.append(exc)

    real_adapter.core.read_all_servo_pos.side_effect = blocked_read
    worker = threading.Thread(target=tick, daemon=True)
    worker.start()
    try:
        assert entered.wait(2)
        # Feedback I/O must not hold the lock needed by the UI to pause.
        assert controller.lock.acquire(timeout=.5)
        try:
            controller.pause()
        finally:
            controller.lock.release()
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive() and not errors
    real_adapter.core.groupSyncWrite.txPacket.assert_not_called()


def test_disk_confirmation_is_never_trusted_or_saved(tmp_path):
    cfg = fixture_config(settings.defaults())
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    assert not settings.load(path)["endpoints_confirmed"]
    settings.save(cfg, path)
    assert not json.loads(path.read_text(encoding="utf-8"))["endpoints_confirmed"]
    assert cfg["endpoints_confirmed"]  # Saving must not mutate runtime state.


def connect_fake_live(c, monkeypatch):
    b = FixtureHand()
    b.simulated = False
    monkeypatch.setattr("gesture_hand.controller.Project10Hand", lambda: b)
    c.handle("connect", (False, "FAKE"))


def drain(c):
    while not c.actions.empty():
        c.handle_queued(c.actions.get_nowait())


def test_reload_cannot_restore_confirmation(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    legacy = fixture_config(settings.defaults())
    monkeypatch.setattr(settings, "load", lambda: legacy)
    ui = SimpleNamespace(controller=controller, curve_points={})
    Backend.reload_config(ui)
    drain(controller)
    assert not controller.config["endpoints_confirmed"]
    controller.offer(observation())
    with pytest.raises(ValueError, match="确认"):
        controller.arm()


def test_explicit_confirmation_is_bound_to_connection(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    cfg = fixture_config(settings.defaults())
    first = controller.snapshot()["connection_id"]
    controller.request("configure", cfg, confirmation_connection=first)
    drain(controller)
    assert controller.config["endpoints_confirmed"]
    controller.offer(observation())
    controller.arm()
    assert controller.armed
    controller.request("disconnect")
    drain(controller)
    connect_fake_live(controller, monkeypatch)
    # A delayed UI apply from the former connection cannot confirm the new one.
    controller.request("configure", cfg, confirmation_connection=first)
    drain(controller)
    assert not controller.config["endpoints_confirmed"]
    controller.offer(observation())
    with pytest.raises(ValueError, match="确认"):
        controller.arm()


def test_queued_confirmation_cannot_cross_disconnect(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    old = controller.snapshot()["connection_id"]
    controller.request("disconnect")
    controller.request("connect", (False, "FAKE"))
    controller.request("configure", fixture_config(settings.defaults()),
                       confirmation_connection=old)
    drain(controller)
    assert not controller.config["endpoints_confirmed"]


def test_controller_start_does_not_trust_confirmation():
    c = Controller(fixture_config(settings.defaults()))
    try:
        assert not c.config["endpoints_confirmed"]
    finally:
        c.close()
        c.thread.join(2)


def test_backend_confirmation_and_apply_accept_current_connection(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    cfg = fixture_config(settings.defaults())
    backend = SimpleNamespace(controller=controller, confirmation_connection=None,
                              gather=lambda form: cfg, config_data=cfg,
                              curve_points={}, events=deque())
    monkeypatch.setattr(settings, "save", Mock())
    Backend.confirm_endpoints(backend, True)
    assert backend.confirmation_connection == controller.snapshot()["connection_id"]
    Backend.apply_config(backend, {})
    drain(controller)
    assert controller.config["endpoints_confirmed"]
    controller.offer(observation())
    controller.arm()
    assert controller.armed


def test_preview_settings_do_not_read_mapping_form():
    # Regression: a half-filled mapping row (even a "-" on a disabled channel)
    # must not block preview; only the four vision fields are read.
    assert Backend.vision_fields("0", "640", "480", "任意单手") ==         {"camera": 0, "width": 640, "height": 480, "hand": "Any"}
    with pytest.raises(ValueError):
        Backend.vision_fields("abc", "640", "480", "任意单手")


def test_start_preview_accepts_incomplete_mapping_and_keeps_bus_paused(monkeypatch):
    import gesture_hand.ui as module
    worker = Mock()
    factory = Mock(return_value=worker)
    monkeypatch.setattr(module, "VisionWorker", factory)
    monkeypatch.setattr(module, "save_state", Mock())
    backend = SimpleNamespace(
        vision=None, source_name="摄像头", theme_name="深色",
        bus_kind="HLS实机", port_text="", _save_ui_state=Mock(),
        controller=Mock(), history=[], vision_generation=0, preview_running=False,
        _obs_lock=threading.Lock(), _latest_obs=object(), _latest_fps=30., _latest_jpeg=b"old frame",
        vision_fields=Backend.vision_fields)
    Backend.start_vision(backend, "0", "640", "480", "任意单手")
    assert factory.call_args.args[0] == {"camera": 0, "width": 640, "height": 480, "hand": "Any", "theme": "深色"}
    worker.start.assert_called_once()
    backend.controller.pause.assert_called_once()
    backend.controller.request.assert_not_called()
    assert backend.preview_running
    assert backend._latest_obs is None and backend._latest_fps == 0. and backend._latest_jpeg is None


@pytest.mark.parametrize("source,expected_simulated", [("camera", False), ("video", True)])
def test_stop_preview_reports_the_running_source(source, expected_simulated):
    # Regression: the stop observation must carry the actually-running source,
    # not the possibly re-selected dropdown value.
    vision = SimpleNamespace(source=source, stop=Mock())
    backend = SimpleNamespace(vision=vision, vision_generation=7, preview_running=True,
                              controller=SimpleNamespace(offer=Mock(), pause=Mock()),
                              events=deque(), _obs_lock=threading.Lock())
    Backend.stop_vision(backend)
    offered = backend.controller.offer.call_args[0][0]
    assert offered.source == source and offered.simulated is expected_simulated
    assert not offered.valid and backend.vision_generation == 8
    vision.stop.assert_called_once()
    assert not backend.preview_running and backend.events


def test_stop_preview_without_any_source_stays_unknown():
    backend = SimpleNamespace(vision=None, vision_generation=1, preview_running=True,
                              controller=SimpleNamespace(offer=Mock(), pause=Mock()),
                              events=deque(), _obs_lock=threading.Lock())
    Backend.stop_vision(backend)
    offered = backend.controller.offer.call_args[0][0]
    assert offered.source == "unknown" and not offered.simulated and not offered.valid


@pytest.mark.parametrize("command,payload", [
    ("debug_move", ({"index": 123}, 10)), ("debug_reset", "index"), ("reset_all", 10)])
def test_pause_revokes_queued_and_delayed_debug(controller, monkeypatch, command, payload):
    connect_fake_live(controller, monkeypatch)
    guard = controller.snapshot()
    controller.request(command, payload, motion_guard=guard)
    controller.request("pause")
    drain(controller)
    assert controller.backend.commands == []
    with pytest.raises(ValueError, match="已取消"):
        controller.request(command, payload, motion_guard=guard)


def test_estop_before_close_is_serviced_after_blocked_feedback():
    c = Controller(settings.defaults())
    bus = FixtureHand()
    bus.connect()
    c.backend, c.connected = bus, True
    entered, release = threading.Event(), threading.Event()
    order = []
    def read():
        entered.set()
        assert release.wait(3)
        return dict(bus.base)
    bus.read_offsets = read
    bus.emergency_stop = lambda: (order.append("torque_off") or {n: (True, "") for n in settings.CHANNELS})
    bus.disconnect = lambda: order.append("disconnect")
    try:
        c.request("read")
        assert entered.wait(2)
        c.emergency_stop()
        c.close()
    finally:
        release.set()
        c.close()
        c.thread.join(3)
    assert order == ["torque_off", "disconnect"] and not c.thread.is_alive()


def test_one_bad_frame_is_latched_until_operator_rearms(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    controller.config = fixture_config(settings.defaults())
    controller.offer(observation())
    controller.arm()
    controller.offer(observation(valid=False))
    controller.offer(observation())
    controller.tick(time.monotonic())
    assert not controller.armed and not controller.backend.commands
    controller.config["hand"] = "Left"
    with pytest.raises(ValueError, match="左右手"):
        controller.arm()


def test_queued_and_saved_confirmations_cannot_cross_invalidation(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    cfg = fixture_config(settings.defaults())
    snapshot = controller.snapshot()
    controller.request("configure", cfg, confirmation_connection=snapshot["connection_id"])
    controller.invalidate_endpoints()
    drain(controller)
    assert not controller.config["endpoints_confirmed"]
    controller.offer(observation())
    with pytest.raises(ValueError, match="重新核对"):
        controller.arm(review={**snapshot, "confirmed": True})
    controller.arm(review={**controller.snapshot(), "confirmed": True})
    assert controller.armed
    controller.invalidate_endpoints()
    assert not controller.armed
    with pytest.raises(ValueError, match="确认"):
        controller.arm()


def test_preflight_rejects_unreachable_closed_endpoint(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    controller.config = fixture_config(settings.defaults())
    controller.backend.base["middle"] = settings.POSITION_LIMIT
    controller.offer(observation())
    with pytest.raises(ValueError, match="中指"):
        controller.arm()
    assert not controller.armed and not controller.backend.commands


def test_connect_restore_and_reset_reject_invalid_absolute_base(monkeypatch):
    from gesture_hand.robot import _restore_base_snapshot
    hand = Project10Hand()
    bad = dict.fromkeys(settings.CHANNELS, 0)
    bad["ring"] = settings.POSITION_LIMIT + 1
    core = Mock(base_positions=bad.copy(), SERVO_LOCK=threading.RLock())
    core.connect_serial.return_value = (True, "")
    monkeypatch.setattr(hand, "_load", lambda: core)
    with pytest.raises(ValueError, match="基准"):
        hand.connect("FAKE")
    core.disconnect_serial.assert_called_once()
    hand.core, hand.connected = core, True
    hand.base = dict.fromkeys(settings.CHANNELS, 0)
    hand.base_history["auto"] = [{"id": "bad", "positions": bad}]
    with pytest.raises(ValueError, match="基准"):
        _restore_base_snapshot(hand, "auto", "bad")
    assert not any(hand.base.values())
    hand.base.update(bad)
    with pytest.raises(ValueError, match="基准"):
        hand.reset_to_base(["ring"])
    core.send_reset.assert_not_called()


@pytest.mark.parametrize("cancel", [True, False])
def test_reset_rechecks_at_packet_boundary_and_uses_requested_speed(monkeypatch, cancel):
    hand = Project10Hand()
    core = hand._load()
    hand.connected = True
    hand.base = dict.fromkeys(settings.CHANNELS, 0)
    monkeypatch.setattr(hand, "read_offsets", lambda: dict(hand.base))
    gate = [True]
    sync = Mock()
    def add_param(*_):
        gate[0] = not cancel
        return True
    sync.addParam.side_effect = add_param
    sync.txPacket.return_value = core.COMM_SUCCESS
    monkeypatch.setattr(core, "groupSyncWrite", sync)
    packet = Mock(return_value=b"FAKE")
    monkeypatch.setattr(core, "build_sync_write_packet", packet)
    assert hand.reset_to_base(["index"], speed=12, can_send=lambda: gate[0]) is (not cancel)
    packet.assert_called_once_with(0, 12)
    assert sync.txPacket.call_count == int(not cancel)


def test_manual_snapshot_delete_survives_reconnect():
    from gesture_hand.robot import _save_base_snapshot, _remove_base_snapshot
    hand = Project10Hand()
    hand.base = dict.fromkeys(settings.CHANNELS, 15)
    saved = _save_base_snapshot(hand, "manual", True)
    fresh = Project10Hand()
    assert len(fresh.base_history["manual"]) == 1
    _remove_base_snapshot(fresh, "manual", saved["id"])
    assert Project10Hand().base_history["manual"] == []


@pytest.mark.parametrize("span,values,accepted", [
    (.08, [.5]*5, False), (.85, [.1,.3,.5,.7,.9], False), (.85, [.5]*5, True)])
def test_human_capture_requires_stable_time_window(controller, span, values, accepted):
    backend = Backend.__new__(Backend)
    backend.controller, backend.config_data = controller, settings.defaults()
    backend.events, backend._obs_lock, backend.preview_running = deque(), threading.Lock(), True
    now = time.monotonic() - .01
    backend.history = deque(observation(captured=now-span+i*span/4,
                                        features=dict.fromkeys(settings.CHANNELS, v))
                            for i, v in enumerate(values))
    if accepted:
        assert backend.capture_human("human_closed", "index") == {"index": .5}
        assert not controller.config["endpoints_confirmed"]
    else:
        with pytest.raises(ValueError):
            backend.capture_human("human_closed", "index")


def test_capture_restarts_after_camera_gap(controller):
    backend = Backend.__new__(Backend)
    backend.controller, backend.config_data = controller, settings.defaults()
    backend.events, backend._obs_lock, backend.preview_running = deque(), threading.Lock(), True
    now = time.monotonic()
    def frames(ages):
        return deque(observation(captured=now-age, features=dict.fromkeys(settings.CHANNELS, .4))
                     for age in ages)
    backend.history = frames([.98, .96, .95, .06, .02])
    with pytest.raises(ValueError):
        backend.capture_human("human_closed", "thumb_mid")
    backend.history = frames([.85, .65, .45, .25, .05])
    assert backend.capture_human("human_closed", "thumb_mid") == {"thumb_mid": .4}


def test_steady_target_checks_feedback_without_transmitting(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    controller.config = fixture_config(settings.defaults())
    controller.offer(observation(features=dict.fromkeys(settings.CHANNELS, 0.)))
    controller.arm()
    controller.last_feedback_time -= 1
    controller.backend.read_offsets = Mock(side_effect=RuntimeError("feedback timeout"))
    with pytest.raises(RuntimeError, match="feedback timeout"):
        controller.tick(time.monotonic())
    assert not controller.backend.commands


def test_slider_keeps_latest_target_and_pause_revokes_delayed_arm(controller, monkeypatch):
    connect_fake_live(controller, monkeypatch)
    controller.config = fixture_config(settings.defaults())
    controller.offer(observation())
    guard = controller.snapshot()
    for target in (10, 20, 30):
        controller.request("debug_move", ({"index": target}, 10), motion_guard=guard)
    drain(controller)
    assert controller.backend.commands == [{"index": 30}]
    review = {**controller.snapshot(), "confirmed": True}
    controller.request("pause")
    with pytest.raises(ValueError, match="已取消"):
        Backend.arm(SimpleNamespace(controller=controller), review)
    drain(controller)
    assert not controller.armed
