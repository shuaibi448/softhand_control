from hls_fixtures import FixtureHand, fixture_config
import time
import threading
from unittest.mock import Mock

import pytest

from gesture_hand.config import CHANNELS, defaults, validate
from gesture_hand.controller import Controller, SessionRecorder
from gesture_hand.mapping import Observation, bend_features
from gesture_hand.robot import Project10Hand


@pytest.fixture
def controller(monkeypatch):
    monkeypatch.setattr("gesture_hand.controller.Project10Hand", FixtureHand)
    value = Controller(defaults())
    # Stop the background loop so tests drive its state machine deterministically.
    value.close()
    value.thread.join(2)
    assert not value.thread.is_alive()
    value.stop_event.clear()
    yield value
    value.recorder.close()


@pytest.fixture
def envelope_on(monkeypatch):
    """Switch the per-servo envelope guard on for tests that exercise it.

    The shipped configuration has the guard OFF (operator decision), so the
    default FixtureHand accepts any target within ±20000.
    """
    import hls_fixtures
    from gesture_hand import config
    monkeypatch.setattr(config, "ENVELOPE_LIMITS", dict(config.DEFAULT_LIMITS))
    monkeypatch.setattr(hls_fixtures, "_ENVELOPE_FORCE", True)


def live_observation(simulated=False, hand="Right"):
    return Observation(time.monotonic(), True, dict.fromkeys(CHANNELS, .9), "Closed_Fist", .95, hand, simulated=simulated)


def connected(c, *, simulated=False):
    backend = FixtureHand()
    backend.simulated = simulated
    backend.connect()
    c.backend = backend
    c.connected = True
    c.config = fixture_config(defaults())
    c.offer(live_observation(simulated=simulated))
    return backend


def test_connect_does_not_arm_or_move(controller):
    controller.handle("connect", (False, "TEST"))
    assert controller.connected and not controller.armed
    assert controller.backend.commands == []


def queue_sequence(c, steps=None):
    steps = steps or [{"names": ["index"], "deltas": {"index": 100}, "wait": 1},
                      {"names": ["index"], "deltas": {"index": 200}, "wait": 0}]
    c.request("run_preset", dict(name="测试动作", steps=steps, speed=45,
                                connection_id=c.connection_id, bases=c.backend.base.copy()))
    return c.actions.get_nowait()


def test_sequence_runs_without_camera_uses_baseline_targets_and_nonblocking_dwell(controller):
    backend = connected(controller)
    controller.observation = None
    backend.base["index"] = 1234
    controller.armed = True
    controller.handle_queued(queue_sequence(controller))
    assert not controller.armed and controller.snapshot()["sequence"]["running"]
    now = time.monotonic()
    controller.tick(now)
    assert backend.positions["index"] == 1334
    controller.tick(now + .5)
    assert len(backend.commands) == 1
    controller.tick(now + 1.1)
    assert backend.positions["index"] == 1434  # +200 relative to base, not previous step
    controller.tick(now + 1.3)
    assert not controller.snapshot()["sequence"]["running"] and not controller.armed


@pytest.mark.parametrize("cancel", ["pause", "estop", "fault", "disconnect", "base", "connection"])
def test_sequence_cancellation_blocks_remaining_steps(controller, cancel):
    backend = connected(controller)
    controller.handle_queued(queue_sequence(controller))
    controller.tick(time.monotonic())
    assert len(backend.commands) == 1
    if cancel == "pause":
        controller.pause()
    elif cancel == "estop":
        controller.emergency_stop()
    elif cancel == "fault":
        controller.faulted = True
    elif cancel == "disconnect":
        controller.connected = False
    elif cancel == "base":
        backend.base["index"] += 1
    else:
        controller.connection_id += 1
    controller.tick(time.monotonic() + 10)
    assert len(backend.commands) == 1
    assert not controller.snapshot()["sequence"]["running"]


def test_pending_sequence_is_cancelled_by_later_pause(controller):
    backend = connected(controller)
    command = queue_sequence(controller)
    controller.pause()
    controller.handle_queued(command)
    controller.tick(time.monotonic())
    assert controller.sequence is None and not backend.commands


def test_all_steps_are_preflighted_before_first_movement(controller):
    backend = connected(controller)
    backend.base["index"] = 19900
    with pytest.raises(ValueError, match="第 2 步"):
        controller.handle_queued(queue_sequence(controller))
    assert not backend.commands


def test_pending_sequence_rejects_changed_baseline(controller):
    backend = connected(controller)
    command = queue_sequence(controller)
    backend.base["index"] = 1
    with pytest.raises(ValueError, match="基准已变化"):
        controller.handle_queued(command)
    assert not backend.commands


def test_pause_during_sequence_feedback_prevents_first_packet(controller):
    backend = connected(controller)
    controller.handle_queued(queue_sequence(controller))
    read = backend.read_offsets
    backend.read_offsets = lambda: (controller.pause(), read())[1]
    controller.tick(time.monotonic())
    assert not backend.commands and controller.sequence is None


def test_follow_cannot_start_during_manual_sequence(controller):
    connected(controller)
    controller.handle_queued(queue_sequence(controller))
    with pytest.raises(ValueError, match="停止当前动作"):
        controller.arm()
    assert not controller.armed


def test_pause_inside_backend_sequence_send_prevents_packet(controller):
    backend = connected(controller)
    controller.handle_queued(queue_sequence(controller))
    move = backend.move
    def interrupted_move(deltas, speed, *, can_send=None):
        controller.pause()
        return move(deltas, speed, can_send=can_send)
    backend.move = interrupted_move
    controller.tick(time.monotonic())
    assert not backend.commands and controller.sequence is None


def test_sequence_refuses_incomplete_feedback(controller):
    backend = connected(controller)
    controller.handle_queued(queue_sequence(controller))
    backend.read_offsets = lambda: {"index": 0}
    with pytest.raises(RuntimeError, match="反馈未读齐"):
        controller.tick(time.monotonic())
    assert not backend.commands


def test_global_reset_returns_all_channels_to_current_base_and_pauses(controller):
    backend = connected(controller)
    backend.base = {name: 100 + i for i, name in enumerate(CHANNELS)}
    backend.positions = {name: backend.base[name] + 200 for name in CHANNELS}
    controller.armed = True
    controller.request("reset_all", 45)
    assert not controller.armed
    controller.handle_queued(controller.actions.get_nowait())
    assert backend.positions == backend.base
    assert len(backend.commands) == 1


@pytest.mark.parametrize("cancel", ["pause", "fault", "disconnect", "estop"])
def test_pending_global_reset_cannot_override_cancellation(controller, cancel):
    backend = connected(controller)
    controller.request("reset_all", 45)
    command = controller.actions.get_nowait()
    if cancel == "pause":
        controller.pause()
    elif cancel == "fault":
        controller.faulted = True
    elif cancel == "disconnect":
        controller.connected = False
    else:
        controller.estop_event.set()
    controller.handle_queued(command)
    assert not backend.commands


def test_pause_during_global_reset_feedback_prevents_send(controller):
    backend = connected(controller)
    controller.request("reset_all", 45)
    read = backend.read_offsets
    backend.read_offsets = lambda: (controller.pause(), read())[1]
    controller.handle_queued(controller.actions.get_nowait())
    assert not backend.commands


def test_endpoint_sample_is_a_fresh_read_and_does_not_move(controller):
    backend = connected(controller, simulated=False)
    backend.positions["index"] = 321
    controller.feedback = {"index": -999}
    done, result = threading.Event(), {}
    controller.handle("sample_position", ("index", controller.connection_id, done, result))
    assert done.is_set() and result["value"] == 321
    assert result["base"] == 0 and not backend.commands


@pytest.mark.parametrize("problem", ["simulated", "changed_connection", "fault"])
def test_endpoint_sample_rejects_untrustworthy_state(controller, problem):
    backend = connected(controller, simulated=problem == "simulated")
    connection = controller.connection_id
    if problem == "changed_connection":
        controller.connection_id += 1
    if problem == "fault":
        controller.faulted = True
    done, result = threading.Event(), {}
    controller.handle("sample_position", ("index", connection, done, result))
    assert done.is_set() and "error" in result and not backend.commands


def test_preview_never_sends(controller):
    backend = connected(controller)
    controller.tick(time.monotonic())
    assert backend.commands == []


def test_arming_slews_from_feedback_and_pause_stops_new_commands(controller):
    backend = connected(controller)
    # Pin a low rate so this test keeps exercising the limiter itself rather
    # than the (much higher) shipped default.
    controller.config["max_delta_per_second"] = 300.
    controller.arm()
    controller.limiter.last_time -= .1
    controller.tick(time.monotonic())
    assert backend.commands and max(backend.commands[-1].values()) <= 31
    controller.pause()
    count = len(backend.commands)
    controller.tick(time.monotonic() + .1)
    assert len(backend.commands) == count


@pytest.mark.parametrize("problem", ["lost", "stale", "different_hand"])
def test_invalid_or_changed_input_disarms(controller, problem):
    backend = connected(controller)
    controller.arm()
    now = time.monotonic()
    if problem == "lost":
        obs = Observation(now, False)
    elif problem == "stale":
        obs = Observation(now - 1, True, dict.fromkeys(CHANNELS, .9), hand="Right")
    else:
        obs = live_observation(True, hand="Left")
    controller.offer(obs)
    controller.tick(now)
    assert not controller.armed and not backend.commands


def test_replay_and_simulated_input_never_drive_real_backend(controller):
    connected(controller, simulated=False)
    controller.offer(live_observation(simulated=True))
    with pytest.raises(ValueError, match="回放输入"):
        controller.arm()


def test_missing_hardware_endpoints_prevent_live_motion(controller):
    connected(controller, simulated=False)
    controller.config = defaults()
    with pytest.raises(ValueError):
        controller.arm()
    assert not controller.armed


def test_pending_arm_cannot_override_later_pause(controller):
    backend = connected(controller)
    epoch = controller.epoch
    controller.pause()
    controller.handle("arm", epoch)
    assert not controller.armed and not backend.commands


def test_pause_during_feedback_read_cancels_arm(controller):
    backend = connected(controller)
    original = backend.read_offsets

    def interrupted_read():
        controller.pause()
        return original()

    backend.read_offsets = interrupted_read
    controller.arm()
    assert not controller.armed


def test_real_adapter_rejects_envelope_and_absolute_overflow_without_writing():
    adapter = Project10Hand()
    adapter.connected = True
    adapter.base = dict.fromkeys(CHANNELS, 0)
    adapter.core = Mock(POSITION_LIMIT=20000)
    adapter.core.check_offset_limit.return_value = (False, "outside range")
    with pytest.raises(ValueError):
        adapter.move({"index": 8001}, 45)
    adapter.core.move_to_absolute_positions.assert_not_called()
    adapter.core.check_offset_limit.return_value = (True, "")
    adapter.base["index"] = 19999
    with pytest.raises(ValueError, match="绝对"):
        adapter.move({"index": 2}, 45)
    adapter.core.move_to_absolute_positions.assert_not_called()


def test_estop_latch_prevents_rearming(controller):
    connected(controller)
    controller.faulted = True
    with pytest.raises(ValueError):
        controller.arm()


@pytest.mark.parametrize("register,comm,error,expected", [(0, 0, 0, True), (1, 0, 0, False), (0, -1, 0, False), (0, 0, 1, False)])
def test_real_estop_checks_register_readback(register, comm, error, expected):
    import threading
    adapter = Project10Hand()
    adapter.connected = True
    adapter.core = Mock(SERVO_LOCK=threading.RLock(), COMM_SUCCESS=0, HLS_TORQUE_ENABLE=40,
                        SERVO_CONFIG={"index": 7})
    adapter.core.emergency_stop_torque_off.return_value = {"index": (True, "sent")}
    adapter.core.packetHandler.read1ByteTxRx.return_value = register, comm, error
    assert adapter.emergency_stop()["index"][0] is expected


def test_missing_feedback_aborts_real_send():
    adapter = Project10Hand()
    adapter.connected = True
    adapter.base = dict.fromkeys(CHANNELS, 0)
    adapter.core = Mock(POSITION_LIMIT=20000)
    adapter.core.check_offset_limit.return_value = True, ""
    adapter.read_offsets = Mock(side_effect=RuntimeError("反馈未读齐"))
    with pytest.raises(RuntimeError, match="反馈未读齐"):
        adapter.move({"index": 20}, 45)
    adapter.core.move_to_absolute_positions.assert_not_called()


def test_new_real_connection_invalidates_old_endpoint_confirmation(controller, monkeypatch):
    import gesture_hand.controller as module
    backend = FixtureHand()
    backend.simulated = False
    monkeypatch.setattr(module, "Project10Hand", lambda: backend)
    controller.config = fixture_config(defaults())
    controller.handle("connect", (False, "FAKE"))
    assert not controller.config["endpoints_confirmed"]


def test_csv_has_consistent_columns_and_closes(tmp_path, monkeypatch):
    import csv
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    recorder = SessionRecorder()
    folder = recorder.start(defaults(), {"source": "未连接总线（仅预览）", "simulated": False, "armed": False}, defaults())
    recorder.write(live_observation(), {"index": 123}, "preview")
    recorder.write(Observation(time.monotonic(), False), {}, "lost")
    recorder.close()
    with (folder / "observations.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 2 and all(None not in r for r in rows)
    assert rows[0]["target_index"] == "123" and rows[1]["target_index"] == ""
    assert recorder.file is None


def test_record_snapshot_keeps_effective_mapping_and_names_its_source(controller, tmp_path, monkeypatch):
    import json
    from pathlib import Path
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    connected(controller)
    controller.offer(live_observation())
    controller.config = fixture_config(controller.config)
    controller.arm()
    controller.handle("record", None)
    folder = Path(controller.recorder.file.name).parent
    # The recording stores the actual channel profile used for the run.
    snapshot = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    assert snapshot["channels"]["index"]["closed_delta"] == 1000
    meta = json.loads((folder / "recording_meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "HLS实机" and not meta["simulated"] and meta["armed"]
    assert meta["mapping_source"] == "user" and meta["connection_id"] == controller.connection_id


def test_record_without_bus_marks_preview_source(controller, tmp_path, monkeypatch):
    import json
    from pathlib import Path
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("record", None)
    folder = Path(controller.recorder.file.name).parent
    meta = json.loads((folder / "recording_meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "未连接总线（仅预览）"
    assert not meta["simulated"] and not meta["armed"]


def test_record_keeps_user_profile_and_separates_input_from_bus(controller, tmp_path, monkeypatch):
    import json
    from dataclasses import replace
    from pathlib import Path
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("connect", (False, "TEST"))
    controller.config = fixture_config(controller.config)
    controller.offer(replace(live_observation(), source="camera"))
    controller.arm()
    controller.handle("record", None)
    folder = Path(controller.recorder.file.name).parent
    user = json.loads((folder / "user_config.json").read_text(encoding="utf-8"))
    effective = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    meta = json.loads((folder / "recording_meta.json").read_text(encoding="utf-8"))
    assert user["channels"]["index"]["closed_delta"] == 1000
    assert effective["channels"]["index"]["closed_delta"] == 1000
    assert meta["simulated"] is False and meta["input_simulated"] is False
    assert meta["input_source"] == "camera" and meta["mapping_source"] == "user"


@pytest.mark.parametrize("change", ["connect", "disconnect", "configure", "arm"])
def test_record_stops_before_mapping_or_connection_changes(controller, tmp_path, monkeypatch, change):
    import json
    from pathlib import Path
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    if change != "connect":
        controller.handle("connect", (False, "TEST"))
        controller.offer(live_observation())
        controller.config = fixture_config(controller.config)
    controller.handle("record", None)
    folder = Path(controller.recorder.file.name).parent
    original = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    payloads = {"connect": (False, "TEST"), "disconnect": None,
                "configure": (defaults(), None), "arm": None}
    controller.handle(change, payloads[change])
    assert controller.recorder.file is None
    assert json.loads((folder / "config.json").read_text(encoding="utf-8")) == original


def test_record_after_disconnect_labels_user_mapping_independently(controller, tmp_path, monkeypatch):
    import json
    from pathlib import Path
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("connect", (False, "TEST"))
    controller.offer(live_observation())
    controller.config = fixture_config(controller.config)
    controller.arm()
    controller.handle("disconnect", None)
    controller.handle("record", None)
    folder = Path(controller.recorder.file.name).parent
    meta = json.loads((folder / "recording_meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "未连接总线（仅预览）" and not meta["simulated"]
    assert meta["mapping_source"] == "user"


class ProbeBackend:
    """Temporary-connect probe: fails at the given stage, remembers cleanup."""
    simulated = False

    def __init__(self, fail_at):
        self.fail_at = fail_at
        self.disconnected = False

    def connect(self, _port):
        if self.fail_at == "connect":
            raise RuntimeError("串口不存在")

    def read_offsets(self):
        if self.fail_at == "feedback":
            raise RuntimeError("反馈未读齐，停止跟随")
        return dict.fromkeys(CHANNELS, 0)

    def disconnect(self):
        self.disconnected = True


@pytest.mark.parametrize("fail_at,message", [("connect", "串口不存在"), ("feedback", "反馈未读齐")])
def test_failed_connect_or_first_feedback_keeps_recording(controller, tmp_path, monkeypatch, fail_at, message):
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("record", None)
    assert controller.recorder.file is not None
    probe, before_id = ProbeBackend(fail_at), controller.connection_id
    monkeypatch.setattr(module, "Project10Hand", lambda: probe)
    with pytest.raises(RuntimeError, match=message):
        controller.handle("connect", (False, "COMX"))
    # The probe alone is released; old state and the running recording stay.
    assert probe.disconnected
    assert controller.recorder.file is not None
    assert not controller.connected and not controller.armed
    assert controller.connection_id == before_id
    assert controller.backend is not probe


def test_failed_recording_close_during_connect_releases_probe(controller, tmp_path, monkeypatch):
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("record", None)
    probe, before_id = ProbeBackend(None), controller.connection_id
    monkeypatch.setattr(module, "Project10Hand", lambda: probe)

    def broken_close(_reason):
        raise OSError("CSV文件被占用")

    monkeypatch.setattr(controller, "stop_recording", broken_close)
    with pytest.raises(OSError, match="CSV文件被占用"):
        controller.handle("connect", (False, "COMX"))
    # The probe was already connected; the handover failure must still
    # disconnect it and leave the controller unpublished.
    assert probe.disconnected
    assert not controller.connected and controller.connection_id == before_id
    assert controller.backend is not probe


def test_rebase_requires_connection(controller):
    with pytest.raises(ValueError, match="请先连接总线"):
        controller.handle("rebase", None)


def test_rebase_reanchors_sim_bus_pauses_and_clears_confirmation(controller, tmp_path, monkeypatch):
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("connect", (False, "TEST"))
    controller.offer(live_observation())
    controller.config = fixture_config(controller.config)
    controller.arm()
    assert controller.armed
    controller.handle("record", None)
    # The hand "drifted" to a new pose after connecting; re-baseline there.
    backend = controller.backend
    backend.positions.update({"index": 120, "middle": -30})
    controller.handle("rebase", None)
    assert not controller.armed and controller.recorder.file is None
    assert backend.base["index"] == 120 and backend.base["middle"] == -30
    assert controller.feedback["index"] == 0 and controller.feedback["middle"] == 0
    assert not controller.config["endpoints_confirmed"]
    assert "基准已重设" in controller.status and "漂移" in controller.status


def real_rebase_adapter(positions):
    import threading
    adapter = Project10Hand()
    adapter.connected = True
    adapter.base = dict.fromkeys(CHANNELS, 0)
    adapter.startup_base = dict.fromkeys(CHANNELS, 0)
    adapter.core = Mock(POSITION_LIMIT=20000, base_positions=dict.fromkeys(CHANNELS, 0),
                        SERVO_LOCK=threading.RLock())
    adapter.core.read_all_servo_pos.return_value = positions
    adapter.core.read_feedback.side_effect = lambda name: (positions.get(name), False)
    return adapter


def real_debug_adapter(positions, envelope=6600):
    """Real robot.move_absolute over a stubbed vendor core.

    check_offset_limit mirrors the vendor semantics (offset from current
    position against the per-servo envelope); move_to_absolute_positions is a
    Mock so the test can prove a rejected target never reaches the wire.
    """
    import threading
    adapter = Project10Hand()
    adapter.connected = True
    adapter.base = dict.fromkeys(CHANNELS, 0)
    adapter.startup_base = dict.fromkeys(CHANNELS, 0)
    adapter.core = Mock(POSITION_LIMIT=20000, SERVO_LOCK=threading.RLock())
    adapter.core.read_all_servo_pos.return_value = dict(positions)

    def check_offset_limit(name, delta):
        if -envelope <= delta <= envelope:
            return True, ""
        return False, f"{name}: 变化量 {delta:+} 超出已标定范围 [{-envelope:+}, {envelope:+}]"

    adapter.core.check_offset_limit.side_effect = check_offset_limit
    adapter.core.move_to_absolute_positions.return_value = (True, {})
    return adapter


def test_real_debug_move_envelope_overshoot_is_value_error_before_wire():
    adapter = real_debug_adapter(dict.fromkeys(CHANNELS, 1000))
    with pytest.raises(ValueError, match="超出已标定范围"):
        adapter.move_absolute({"thumb_tip": -6285}, 45)   # -7285 from current 1000
    adapter.core.move_to_absolute_positions.assert_not_called()
    # Within the envelope the target reaches the vendor path unchanged.
    assert adapter.move_absolute({"thumb_tip": -4000}, 45) is True
    adapter.core.move_to_absolute_positions.assert_called_once()


def test_robot_applies_limit_override_to_vendor_core(monkeypatch):
    import gesture_hand.robot as robot_module
    from gesture_hand import config
    # Guard ON: config/offset_limits.json values must be pushed into the
    # vendored core in memory, so the runtime envelope matches the operator's
    # reality.
    limits = {**config.ENVELOPE_LIMITS, "middle": 11972}
    monkeypatch.setattr(robot_module, "LIMITS", limits)
    monkeypatch.setattr(robot_module, "ENVELOPE_ENABLED", True)
    core = Project10Hand()._load()
    assert core.SERVO_OFFSET_LIMITS["middle"] == {"min": -11972, "max": 11972, "calibrated": True}
    assert core.SERVO_OFFSET_LIMITS["index"]["max"] == limits["index"]
    assert core.TEST_LIMIT_MODE is False
    assert core.check_offset_limit("middle", 11973)[0] is False
    assert core.check_offset_limit("middle", 11972) == (True, "")
    # Guard OFF (shipped): the vendor's own TEST_LIMIT_MODE flag makes every
    # channel's envelope the global ±POSITION_LIMIT — the operator's measured
    # 14334-step middle travel passes, the absolute bound still holds.
    monkeypatch.setattr(robot_module, "ENVELOPE_ENABLED", False)
    core = Project10Hand()._load()
    assert core.TEST_LIMIT_MODE is True
    assert core.check_offset_limit("middle", 14334) == (True, "")
    assert core.check_offset_limit("middle", 20001)[0] is False


def test_follow_tracks_full_travel_quickly_in_both_directions(controller):
    # Operator report 2026-12-01: a fist had to be held 10+ s before the hand
    # finished closing, and it would not open back. Root cause: the slew cap
    # (max_delta_per_second 300 steps/s → 11471 steps ≈ 38 s each way), not
    # the envelope guard (no fault was logged during that session).
    backend = connected(controller)
    travel = {"index": 7799, "middle": 11471, "ring": 7371}   # operator's endpoints
    for name, delta in travel.items():
        controller.config["channels"][name]["closed_delta"] = delta
    # The slew cap must never be the bottleneck: it has to sit above
    # speed×50, the servo's own step rate (vendor control_core.py:601).
    assert controller.config["max_delta_per_second"] >= controller.config["speed"] * 50
    controller.arm()
    t = time.monotonic()

    def hold(seconds, bend):
        nonlocal t
        for _ in range(round(seconds * controller.config["send_hz"])):
            t += 1 / controller.config["send_hz"]
            controller.offer(Observation(t, True, dict.fromkeys(CHANNELS, bend), "Closed_Fist", .95, "Right"))
            controller.tick(t)

    offsets = lambda: {n: backend.positions[n] - backend.base[n] for n in travel}
    hold(3, 1.)    # fist: full travel in well under the old 25–38 s
    assert offsets() == travel
    hold(3, 0.)    # open hand: must release back to the open endpoints just as fast
    assert offsets() == dict.fromkeys(travel, 0)


def _hand_landmarks(curl):
    """21 MediaPipe world landmarks (x right, y down, z toward camera). Each
    finger is three chained segments rotating by curl (0 straight, 1 fist)
    toward the palm side — exercises the real bend_features() geometry path."""
    import math
    pts = [(0, 0, 0), (.035, -.03, -.02), (.06, -.055, -.03), (.075, -.08, -.03), (.09, -.10, -.03)]
    for x, length in ((.025, .09), (0., .10), (-.025, .09), (-.045, .08)):
        p = [x, -.07, 0.]
        pts.append(tuple(p))
        angle = 0.
        for seg in (.45, .4, .35):
            angle += math.radians(curl * 110)
            p = [p[0], p[1] + seg * length * math.cos(angle), p[2] - seg * length * math.sin(angle)]
            pts.append(tuple(p))
    return pts


def test_follow_releases_when_the_hand_opens_through_the_real_vision_math(controller):
    # Operator report 2026-12-01: "只能收紧，不能跟着视频识别放松". The vision →
    # target math must be symmetric with the operator's own calibrated profile:
    # open hand → 0, fist → closed endpoint, open again → back to 0.
    connected(controller)
    cfg = defaults()
    cfg["endpoints_confirmed"] = True
    profile = {"index": (7799, .16668, .44087), "middle": (11471, .10665, .47996),
               "ring": (7371, .0876, .43827)}       # operator's mapping.json
    for name, (closed, human_open, human_closed) in profile.items():
        cfg["channels"][name].update(enabled=True, open_delta=0, closed_delta=closed,
                                     human_open=human_open, human_closed=human_closed)
    controller.config = validate(cfg, for_live=True)

    def observe(t, curl):
        gesture = "Closed_Fist" if curl else "Open_Palm"
        return Observation(t, True, bend_features(_hand_landmarks(curl)), gesture, .95, "Right")

    t = time.monotonic()
    controller.offer(observe(t, 0.))
    controller.arm()

    def hold(seconds, curl):
        nonlocal t
        for _ in range(round(seconds * 15)):        # 15 fps camera
            t += 1 / 15
            controller.offer(observe(t, curl))
            controller.tick(t)

    offsets = lambda: {n: backend.positions[n] - backend.base[n] for n in profile}
    backend = controller.backend
    hold(1, 0.)
    assert offsets() == dict.fromkeys(profile, 0)          # open hand: nothing to close
    hold(3, 1.)
    assert offsets() == {n: c for n, (c, _, _) in profile.items()}   # fist: closed endpoints
    hold(3, 0.)
    assert offsets() == dict.fromkeys(profile, 0)          # open again: released, not stuck closed
    assert backend.commands[-1] == dict.fromkeys(profile, 0)
    assert controller.armed and not controller.faulted


def test_manual_snapshots_persist_across_connections(tmp_path, monkeypatch):
    import gesture_hand.robot as robot_module
    from gesture_hand.robot import _save_base_snapshot
    monkeypatch.setattr(robot_module, "ROOT", tmp_path)

    hand = Project10Hand()
    hand.connected = True
    hand.base = dict.fromkeys(CHANNELS, 111)
    snap = _save_base_snapshot(hand, "manual", persistent=True)
    assert (tmp_path / "logs" / "base_snapshots.json").is_file()

    # A reconnect builds a fresh backend; the manual snapshot must survive it.
    fresh = Project10Hand()
    assert fresh.base_history["manual"] == [snap]
    # Saving again appends; auto snapshots never touch the file.
    fresh.base = dict.fromkeys(CHANNELS, 222)
    _save_base_snapshot(fresh, "auto", persistent=False)
    _save_base_snapshot(fresh, "manual", persistent=True)
    third = Project10Hand()
    assert [item["positions"]["index"] for item in third.base_history["manual"]] == [111, 222]
    assert third.base_history["auto"] == []

    # A corrupt file fails open: empty history, never a broken connect.
    (tmp_path / "logs" / "base_snapshots.json").write_text("{not json", encoding="utf-8")
    assert Project10Hand().base_history["manual"] == []


def test_real_rebase_is_atomic_on_incomplete_or_out_of_range_feedback():
    pristine = dict.fromkeys(CHANNELS, 0)
    adapter = real_rebase_adapter({"index": 100})  # incomplete: only one servo answered
    with pytest.raises(RuntimeError, match="反馈未读齐"):
        adapter.set_current_as_base()
    assert adapter.core.base_positions == pristine and adapter.base == pristine
    adapter = real_rebase_adapter({**pristine, "index": 50000})
    with pytest.raises(RuntimeError, match="超出"):
        adapter.set_current_as_base()
    assert adapter.core.base_positions == pristine and adapter.base == pristine


def test_real_rebase_updates_core_and_adapter_base():
    adapter = real_rebase_adapter({name: 100 for name in CHANNELS})
    previous, new_base = adapter.set_current_as_base()
    assert previous == dict.fromkeys(CHANNELS, 0)
    assert new_base == {name: 100 for name in CHANNELS}
    assert adapter.core.base_positions == {name: 100 for name in CHANNELS}
    assert adapter.base == {name: 100 for name in CHANNELS}


def test_set_base_requires_connection(controller):
    with pytest.raises(ValueError, match="请先连接总线"):
        controller.handle("set_base", ("index", 100))


def test_set_base_rejects_bad_target_without_changes(controller):
    connected(controller)
    for payload in (("nope", 100), ("index", "abc"), ("index", 50000), ("index", None)):
        with pytest.raises(ValueError):
            controller.handle("set_base", payload)
    assert controller.backend.base == dict.fromkeys(CHANNELS, 0)


def test_set_base_updates_one_servo_and_clears_confirmation(controller, tmp_path, monkeypatch):
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("connect", (False, "TEST"))
    controller.offer(live_observation())
    controller.config = fixture_config(controller.config)
    controller.arm()
    controller.handle("record", None)
    controller.handle("set_base", ("index", 150))
    backend = controller.backend
    assert backend.base["index"] == 150 and backend.base["middle"] == 0  # one servo only
    assert not controller.armed and controller.recorder.file is None
    assert not controller.config["endpoints_confirmed"]
    # The hand still sits at position 0; with the baseline moved to 150 the
    # relative offset is -150 (unlike whole-hand rebase, the pose did not move).
    assert controller.feedback["index"] == -150
    assert "食指 基准 0 → 150 步" in controller.status and "不驱动舵机" in controller.status


def test_base_here_and_restore_roundtrip(controller):
    controller.handle("connect", (False, "TEST"))
    backend = controller.backend
    backend.positions.update({"index": 220})
    controller.handle("base_here", "index")
    assert backend.base["index"] == 220 and backend.startup_base["index"] == 0
    assert "食指 基准 0 → 220 步" in controller.status
    controller.handle("restore_base", "index")
    assert backend.base["index"] == 0
    assert "220 → 0 步" in controller.status


def test_real_per_servo_base_rejects_incomplete_read():
    adapter = real_rebase_adapter({"index": 100})
    with pytest.raises(RuntimeError, match="反馈未读齐"):
        adapter.set_current_as_servo_base("index")
    assert adapter.base == dict.fromkeys(CHANNELS, 0)


@pytest.mark.parametrize("whole_hand", [True, False])
@pytest.mark.parametrize("moving", [True, None, False])
def test_baseline_uses_only_confirmed_stationary_position(whole_hand, moving):
    positions = dict.fromkeys(CHANNELS, 130)
    adapter = real_rebase_adapter(positions)
    adapter.core.read_feedback.side_effect = lambda n: (113, moving if n == "index" else False)
    capture = adapter.set_current_as_base if whole_hand else lambda: adapter.set_current_as_servo_base("index")
    if moving is False:
        capture()
        assert adapter.base["index"] == 130  # final position read after the motion flag
    else:
        with pytest.raises((ValueError, RuntimeError), match="运动|未读齐"):
            capture()
        assert adapter.base == adapter.core.base_positions == dict.fromkeys(CHANNELS, 0)


@pytest.mark.parametrize("action", ["set_base", "base_here", "restore_base", "rebase", "restore_base_snapshot"])
def test_baseline_change_discards_cached_readback_before_io(controller, action):
    hand = connected(controller)
    hand.positions["index"] = 10
    controller.handle("save_base_snapshot", "auto")
    controller.handle("read", None)
    controller.last_sent = {"index": 10}
    controller.last_feedback_time = controller.last_packet_at = time.monotonic()
    assert controller.feedback["index"] == 10
    payload = {"set_base": ("index", 5), "base_here": "index", "restore_base": "index", "rebase": None,
               "restore_base_snapshot": ("auto", hand.base_history["auto"][0]["id"])}[action]

    def failed_read():
        assert controller.snapshot()["feedback"] == {}
        assert not controller.last_sent and not controller.last_feedback_time and controller.last_packet_at is None
        raise RuntimeError("TEST_ONLY read failed")

    hand.read_offsets = failed_read
    with pytest.raises(RuntimeError, match="基准已更新"):
        controller.handle(action, payload)
    assert controller.snapshot()["feedback"] == {}


def test_pause_cancels_queued_debug_move_and_preserves_same_connection_snapshot(controller):
    hand = connected(controller)
    controller.request("debug_move", ({"index": 100}, 30))
    controller.request("save_base_snapshot", "auto")
    controller.pause()

    controller.handle_queued(controller.actions.get_nowait())
    controller.handle_queued(controller.actions.get_nowait())

    assert not hand.commands
    assert len(hand.base_history["auto"]) == 1


def test_gesture_snapshot_rejects_disconnected_and_superseded_session(controller):
    from gesture_hand.ui import Backend
    from gesture_hand.robot import _load_manual_snapshots
    api = Backend.__new__(Backend)
    api.controller = controller
    with pytest.raises(ValueError, match="连接"):
        api.save_snapshot("manual")
    controller.handle("connect", (False, "FAKE_A"))
    api.save_snapshot("manual")
    queued = controller.actions.get_nowait()
    controller.handle("disconnect", None)
    with pytest.raises(ValueError, match="连接"):
        controller.handle("save_base_snapshot", "manual")
    controller.handle("connect", (False, "FAKE_B"))
    with pytest.raises(ValueError, match="连接"):
        controller.handle_queued(queued)
    assert not _load_manual_snapshots() and not controller.faulted


def test_auto_snapshots_expire_on_real_adapter_reconnect():
    from gesture_hand.robot import _restore_base_snapshot, _save_base_snapshot
    from object_grasp.hand_bench import HandBench
    adapter = real_rebase_adapter(dict.fromkeys(CHANNELS, 100))
    adapter.connected = False
    adapter.core.connect_serial.return_value = adapter.core.disconnect_serial.return_value = (True, "")
    workbench = HandBench(adapter)
    workbench.action("hand_connect", {"port": "FAKE_A"})
    old = _save_base_snapshot(adapter, "auto", False)
    manual = _save_base_snapshot(adapter, "manual", True)
    workbench.action("hand_disconnect", {})
    assert not workbench.snapshot()["base_history"]["auto"]
    adapter.core.base_positions = dict.fromkeys(CHANNELS, 300)
    workbench.action("hand_connect", {"port": "FAKE_B"})
    with pytest.raises(ValueError, match="失效"):
        workbench.action("hand_snapshot_restore", {"kind": "auto", "snapshot_id": old["id"]})
    assert adapter.base["index"] == 300
    _restore_base_snapshot(adapter, "manual", manual["id"])
    assert adapter.base == manual["positions"]


def test_manual_snapshot_writers_merge_and_external_deletions_stay_deleted():
    from gesture_hand.robot import _remove_base_snapshot, _restore_base_snapshot, _save_base_snapshot
    first, second = Project10Hand(), Project10Hand()
    first.base, second.base = (dict.fromkeys(CHANNELS, n) for n in (100, 300))
    a = _save_base_snapshot(first, "manual", True)
    b = _save_base_snapshot(second, "manual", True)
    assert [row["id"] for row in second.base_history["manual"]] == [a["id"], b["id"]]
    _remove_base_snapshot(first, "manual", a["id"])
    with pytest.raises(ValueError, match="失效"):
        _restore_base_snapshot(second, "manual", a["id"])
    with pytest.raises(ValueError, match="失效"):
        _remove_base_snapshot(second, "manual", a["id"])
    assert Project10Hand().base_history["manual"] == [b]


def _write_manual_history(path, positions, ready, start):
    from gesture_hand import robot
    robot._snapshot_file = lambda: path
    hand = Project10Hand()
    ready.set()
    assert start.wait(10)
    for value in positions:
        hand.base = dict.fromkeys(CHANNELS, value)
        robot._save_base_snapshot(hand, "manual", True)


def test_two_processes_can_append_to_one_manual_history():
    import multiprocessing
    from gesture_hand.robot import _snapshot_file
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    workers = []
    try:
        for positions in (range(100, 108), range(300, 308)):
            ready = ctx.Event()
            worker = ctx.Process(target=_write_manual_history, args=(_snapshot_file(), positions, ready, start))
            worker.start()
            workers.append(worker)
            assert ready.wait(10)
        start.set()
        for worker in workers:
            worker.join(10)
            assert worker.exitcode == 0
    finally:
        start.set()
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
            worker.join(5)
    history = Project10Hand().base_history["manual"]
    assert sorted(item["positions"]["index"] for item in history) == [*range(100, 108), *range(300, 308)]


def test_unreadable_manual_snapshot_file_is_preserved(tmp_path):
    from gesture_hand.robot import _save_base_snapshot, _snapshot_file
    hand = Project10Hand()
    hand.base = dict.fromkeys(CHANNELS, 100)
    path = _snapshot_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{")
    with pytest.raises(ValueError, match="原文件"):
        _save_base_snapshot(hand, "manual", True)
    assert path.read_bytes() == b"{"


def test_real_per_servo_base_set_current_and_restore():
    adapter = real_rebase_adapter({name: 100 for name in CHANNELS})
    assert adapter.set_current_as_servo_base("index") == (0, 100)
    assert adapter.core.base_positions["index"] == 100 and adapter.base["index"] == 100
    assert adapter.restore_startup_base("index") == (100, 0)
    assert adapter.set_servo_base_value("index", 2048) == (0, 2048)
    assert adapter.set_servo_base_value("index", 2048) == (2048, 2048)  # unchanged value still succeeds


def test_csv_records_input_source_for_each_observation(tmp_path, monkeypatch):
    import csv
    from dataclasses import replace
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    recorder = SessionRecorder()
    folder = recorder.start(defaults(), {}, defaults())
    try:
        for source in ("camera", "demo", "video"):
            recorder.write(replace(live_observation(source != "camera"), source=source), {}, "preview")
    finally:
        recorder.close()
    with (folder / "observations.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["input_source"] for row in rows] == ["camera", "demo", "video"]
    assert [row["simulated"] for row in rows] == ["False", "True", "True"]


def test_debug_move_requires_connection(controller):
    with pytest.raises(ValueError, match="请先连接总线"):
        controller.handle("debug_move", ({"index": 500}, 45))


def test_debug_move_sends_absolute_and_rejects_out_of_range(controller):
    connected(controller)
    controller.pause("test")
    controller.handle("debug_move", ({"index": 500}, 45))
    assert controller.backend.commands[-1] == {"index": 500}  # absolute, no base offset
    with pytest.raises(ValueError, match="20000"):
        controller.handle("debug_move", ({"index": 90000}, 45))


def test_debug_move_pause_only_blocks_follow(controller):
    # Debug motion must work without arming follow (that is the point of the
    # original debug flow); pause alone revokes only follow-mode packets.
    connected(controller)
    controller.pause("test")
    controller.handle("debug_move", ({"index": 500}, 45))
    assert controller.backend.commands[-1] == {"index": 500}


def test_debug_move_estop_cancels_in_flight(controller):
    # Injecting an e-stop during the feedback read must cancel the debug packet.
    connected(controller)
    c = controller
    original = c.backend.read_offsets

    def estop_during_read():
        c.emergency_stop()
        return original()

    c.backend.read_offsets = estop_during_read
    c.handle("debug_move", ({"index": 500}, 45))
    assert not c.backend.commands or c.backend.commands[-1] != {"index": 500}


def test_debug_move_envelope_overshoot_rejects_without_fault(controller, envelope_on):
    # Slider overshoot (offset beyond the per-servo envelope measured from the
    # CURRENT position) must be a clean ValueError: follow pauses and the user
    # can retry, but the bus must NOT lock into the faulted reconnect state.
    backend = connected(controller)
    controller.pause("test")
    backend.positions["thumb_tip"] = 1000          # current absolute position
    with pytest.raises(ValueError, match="超出"):
        controller.handle("debug_move", ({"thumb_tip": -6285}, 45))   # -7285 from current
    assert not backend.commands
    assert not controller.faulted
    # A target within the envelope still reaches the bus unchanged.
    controller.handle("debug_move", ({"thumb_tip": -4000}, 45))
    assert backend.commands[-1]["thumb_tip"] == -4000


def test_debug_reset_returns_far_out_servo_to_base_without_envelope_check(controller, envelope_on):
    # 中指停在基准外 14334 步（实测端点之外）也要能一键回基准：复位走 vendor
    # 受信路径（send_reset），单步包络检查不适用；普通 debug_move 仍受检。
    backend = connected(controller)
    controller.pause("test")
    backend.positions["middle"] = backend.base["middle"] + 14334
    with pytest.raises(ValueError, match="超出"):
        controller.handle("debug_move", ({"middle": backend.base["middle"]}, 45))
    assert not backend.commands or backend.commands[-1] != {"middle": 0}
    controller.handle("debug_reset", "middle")
    assert backend.positions["middle"] == backend.base["middle"]
    assert backend.commands[-1] == {"middle": 0}


def test_envelope_off_lets_debug_reach_measured_endpoints_and_return(controller, monkeypatch):
    monkeypatch.setattr("hls_fixtures._ENVELOPE_FORCE", False)
    # Shipped configuration: per-servo envelope guard OFF. A middle finger
    # parked 14334 steps out (the operator's measured travel) must be
    # drivable back with a plain debug_move as well — no rejection, no fault.
    backend = connected(controller)
    controller.pause("test")
    backend.positions["middle"] = backend.base["middle"] + 14334
    controller.handle("debug_move", ({"middle": 14334}, 45))
    assert backend.commands[-1] == {"middle": 14334}
    controller.handle("debug_move", ({"middle": 0}, 45))
    assert backend.commands[-1] == {"middle": 0}
    assert not controller.faulted
    # The global ±20000 bound is still enforced by the vendor path.
    with pytest.raises(ValueError, match="±20000"):
        controller.handle("debug_move", ({"middle": 40000}, 45))


def test_debug_reset_requires_connection(controller):
    with pytest.raises(ValueError, match="请先连接总线"):
        controller.handle("debug_reset", "index")


def test_base_snapshots_save_roll_and_restore(controller):
    connected(controller)
    controller.handle("save_base_snapshot", "auto")
    controller.handle("set_base", ("index", 300))
    controller.handle("save_base_snapshot", "auto")
    controller.handle("save_base_snapshot", "auto")  # rolls: only 2 auto entries kept
    history = controller.backend.base_history["auto"]
    assert len(history) == 2 and history[-1]["positions"]["index"] == 300
    # Both auto snapshots hold index=300 (the baseline at save time); restoring
    # the older one re-applies that same baseline, and the report says no drift.
    controller.handle("restore_base_snapshot", ("auto", history[0]["id"]))
    assert controller.backend.base["index"] == 300
    assert "无变化" in controller.status
    assert "已恢复auto快照" in controller.status and "端点确认已清除" in controller.status


def test_manual_snapshot_accumulates_and_deletes(controller):
    connected(controller)
    controller.handle("save_base_snapshot", "manual")
    controller.handle("save_base_snapshot", "manual")
    assert len(controller.backend.base_history["manual"]) == 2
    selected = controller.backend.base_history["manual"][0]["id"]
    controller.handle("delete_base_snapshot", ("manual", selected))
    assert len(controller.backend.base_history["manual"]) == 1
    with pytest.raises(ValueError, match="重新选择"):
        controller.handle("delete_base_snapshot", ("manual", selected))


def test_restore_snapshot_requires_connection(controller):
    with pytest.raises(ValueError, match="请先连接总线"):
        controller.handle("restore_base_snapshot", ("manual", 0))


def test_saving_snapshot_does_not_disarm_follow(controller, tmp_path, monkeypatch):
    import gesture_hand.controller as module
    monkeypatch.setattr(module, "ROOT", tmp_path)
    controller.handle("connect", (False, "TEST"))
    controller.offer(live_observation())
    controller.config = fixture_config(controller.config)
    controller.arm()
    assert controller.armed
    controller.handle("save_base_snapshot", "manual")
    assert controller.armed  # bookkeeping only: follow keeps running
    controller.handle("record", None)
    assert controller.recorder.file is not None
    controller.handle("save_base_snapshot", "auto")
    assert controller.recorder.file is not None  # ...and recording is untouched


def test_legacy_manual_snapshots_keep_distinct_ids_across_reconnects(tmp_path, monkeypatch):
    import json
    from gesture_hand import robot
    path = tmp_path / "base_snapshots.json"
    monkeypatch.setattr(robot, "_snapshot_file", lambda: path)
    legacy = {"time": "2026-01-01 00:00:00", "positions": dict.fromkeys(CHANNELS, 42)}
    path.write_text(json.dumps([legacy, legacy]), encoding="utf-8")
    original = path.read_bytes()
    first, second = Project10Hand(), Project10Hand()
    history = first.base_history["manual"]
    assert len({entry["id"] for entry in history}) == 2
    assert second.base_history["manual"] == history
    assert path.read_bytes() == original


def test_file_reader_waits_for_each_mapping_and_can_stop(controller):
    from dataclasses import replace
    frame = replace(live_observation(), source="video", simulated=True, media_seconds=0)
    ack = controller.offer(frame)
    assert not ack.is_set()
    controller.tick(time.monotonic())
    assert ack.is_set() and not controller.stable_gesture
    # Equal wall-clock stamps still represent two distinct decoded frames.
    later = replace(frame, media_seconds=1.)
    ack = controller.offer(later)
    controller.tick(time.monotonic())
    assert ack.is_set() and controller.stable_gesture == "Closed_Fist"
    interrupted = controller.offer(replace(frame, valid=False))
    camera = replace(frame, source="camera", simulated=False, media_seconds=None)
    assert controller.offer(camera) is None and interrupted.is_set()
    controller.tick(time.monotonic())
    assert not controller.stable_gesture
    final = controller.offer(frame)
    controller.close()
    assert final.is_set()
