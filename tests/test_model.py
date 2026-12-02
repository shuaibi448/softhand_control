import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from gesture_hand.vision import Recognizer, VisionWorker


def test_real_model_recognizes_official_thumb_image_and_empty_frame():
    path = Path(__file__).parent / "fixtures" / "thumb_up.jpg"
    image = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    recognizer = Recognizer()
    try:
        first, _ = recognizer.recognize(image, time.monotonic())
        assert first.valid and first.gesture == "Thumb_Up" and first.score > .6
        assert len(first.features) == 6
        assert np.linalg.norm(first.thumb_direction) == pytest.approx(1.)
    finally:
        recognizer.close()
    recognizer = Recognizer()
    try:
        empty, _ = recognizer.recognize(np.zeros((480, 640, 3), np.uint8), time.monotonic())
        assert not empty.valid
    finally:
        recognizer.close()


def test_video_playback_ends_with_graceful_message(tmp_path):
    # Regression: reaching the end of a file is normal operation and must be
    # reported as such, not through the exception path.
    clip = tmp_path / "clip.avi"
    writer = cv2.VideoWriter(str(clip), cv2.VideoWriter_fourcc(*"MJPG"), 30, (320, 240))
    assert writer.isOpened()
    for shade in range(6):
        writer.write(np.full((240, 320, 3), shade * 40, dtype=np.uint8))
    writer.release()
    received = []
    worker = VisionWorker({"hand": "Any"}, lambda obs, image, fps: received.append((obs, image)),
                          "video", str(clip))
    worker.run()  # blocking; plays the clip to its end
    assert received and any(image is not None for _, image in received[:-1])
    final_obs, final_image = received[-1]
    assert not final_obs.valid and final_image is None
    assert "播放完毕" in final_obs.reason


@pytest.mark.parametrize("source,total,frames,message,level", [
    ("video", 1, 1, "播放完毕", "INFO"),
    ("video", 10, 1, "提前结束", "WARNING"),
    ("video", 10, 4, "4/10", "WARNING"),
    ("video", 0, 0, "未读到有效视频帧", "ERROR"),
    ("video", 0, 1, "无法确认", "WARNING"),
    ("camera", 0, 1, "摄像头读帧失败", "ERROR"),
])
def test_read_failure_classification_and_source(monkeypatch, caplog, source, total, frames, message, level):
    from unittest.mock import Mock
    from gesture_hand.mapping import Observation
    import gesture_hand.vision as module
    cap = Mock()
    cap.read.side_effect = [(True, np.zeros((120, 160, 3), np.uint8))] * frames + [(False, None)]
    cap.get.side_effect = lambda key: total if key == cv2.CAP_PROP_FRAME_COUNT else frames
    recognizer = Mock()
    recognizer.recognize.side_effect = lambda image, captured, hand: (Observation(captured, False), image)
    monkeypatch.setattr(module, "Recognizer", lambda: recognizer)
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: cap)
    received = []
    worker = VisionWorker({"hand": "Any", "camera": 0, "width": 160, "height": 120},
                          lambda obs, image, fps: received.append(obs), source, "fake.avi")
    with caplog.at_level("INFO", logger=module.__name__):
        worker.run()
    assert message in received[-1].reason and not received[-1].valid
    assert all(obs.source == source and obs.simulated == (source == "video") for obs in received)
    assert caplog.records[-1].levelname == level
    cap.release.assert_called_once()
    recognizer.close.assert_called_once()


def test_stopping_during_read_does_not_report_failure(monkeypatch, caplog):
    from unittest.mock import Mock
    import gesture_hand.vision as module
    cap, recognizer = Mock(), Mock()
    monkeypatch.setattr(module, "Recognizer", lambda: recognizer)
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: cap)
    callback = Mock()
    worker = VisionWorker({"hand": "Any"}, callback, "video", "fake.avi")

    def cancelled_read():
        worker.stop()
        return False, None

    cap.read.side_effect = cancelled_read
    with caplog.at_level("INFO", logger=module.__name__):
        worker.run()
    callback.assert_not_called()
    assert not caplog.records
    cap.release.assert_called_once()
    recognizer.close.assert_called_once()


def test_intermittent_graph_error_rebuilds_recognizer_and_preview_continues(monkeypatch, caplog):
    # Regression: MediaPipe's VIDEO-mode graph can abort with an internal
    # packet-ownership error mid-run; the preview must rebuild and continue.
    from unittest.mock import Mock
    from gesture_hand.mapping import Observation
    import gesture_hand.vision as module
    instances = []

    class FlakyRecognizer:
        def __init__(self):
            self.calls = 0
            instances.append(self)

        def recognize(self, image, captured, selected="Any"):
            self.calls += 1
            if len(instances) == 1 and self.calls == 2:
                raise RuntimeError("CalculatorGraph::Run() failed: Packet isn't the sole owner")
            return Observation(captured, True, {}, "Open_Palm", .9, "Right"), image

        def close(self):
            pass

    monkeypatch.setattr(module, "Recognizer", FlakyRecognizer)
    cap = Mock()
    received = []
    worker = VisionWorker({"hand": "Any", "camera": 0, "width": 160, "height": 120},
                          lambda obs, image, fps: received.append(obs), "camera")

    def read():
        if len(received) >= 4:
            worker.stop()
            return False, None
        return True, np.zeros((120, 160, 3), np.uint8)

    cap.read.side_effect = read
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: cap)
    with caplog.at_level("WARNING", logger=module.__name__):
        worker.run()
    assert len(instances) == 2 and instances[0].calls == 2 and instances[1].calls == 3
    assert len(received) == 4 and all(obs.valid for obs in received)
    assert any("重建" in record.getMessage() for record in caplog.records)
    cap.release.assert_called_once()


def test_persistent_graph_error_stops_preview_after_rebuilds(monkeypatch):
    from unittest.mock import Mock
    import gesture_hand.vision as module
    created = []

    class BrokenRecognizer:
        def __init__(self):
            created.append(self)

        def recognize(self, image, captured, selected="Any"):
            raise RuntimeError("CalculatorGraph::Run() failed: Packet isn't the sole owner")

        def close(self):
            pass

    monkeypatch.setattr(module, "Recognizer", BrokenRecognizer)
    cap = Mock()
    cap.read.side_effect = lambda: (True, np.zeros((120, 160, 3), np.uint8))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: cap)
    received = []
    worker = VisionWorker({"hand": "Any", "camera": 0, "width": 160, "height": 120},
                          lambda obs, image, fps: received.append(obs), "camera")
    worker.run()
    assert len(created) == 3  # the initial recognizer plus two rebuild attempts
    final = received[-1]
    assert not final.valid and "sole owner" in final.reason


@pytest.mark.parametrize("frame_ms", [[0, 80, 400], [0, 0, 0]])
@pytest.mark.parametrize("processing_s", [.005, .6])
def test_video_gesture_hold_uses_media_clock(monkeypatch, frame_ms, processing_s):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from gesture_hand import config, vision
    from gesture_hand.mapping import Observation, Planner

    cap = Mock()
    frame = np.zeros((8, 8, 3), np.uint8)
    cap.read.side_effect = [(True, frame)] * 3 + [(False, None)]
    stamps = iter(frame_ms)
    cap.get.side_effect = lambda key: (next(stamps) if key == cv2.CAP_PROP_POS_MSEC else
                                       5 if key == cv2.CAP_PROP_FPS else 3)
    wall = [100.]
    model_times = []
    def recognize(image, stamp, hand):
        model_times.append(stamp)
        wall[0] += processing_s
        return Observation(stamp, True, dict.fromkeys(config.CHANNELS, .5),
                           "Closed_Fist", .95, "Right"), image

    monkeypatch.setattr(vision, "time", SimpleNamespace(monotonic=lambda: wall[0]))
    monkeypatch.setattr(vision, "Recognizer", lambda: SimpleNamespace(recognize=recognize, close=lambda: None))
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: cap)
    planner = Planner(dict(config.defaults(), mode="gesture"))
    stable = []
    def collect(obs, image, fps):
        if obs.valid:
            assert obs.simulated and obs.source == "video" and obs.captured >= 100
            stable.append(planner.update(obs)[1])

    VisionWorker({"hand": "Any"}, collect, "video", "fake.avi").run()
    assert [v - model_times[0] for v in model_times] == pytest.approx(
        [0., .08, .4] if frame_ms[1] else [0., .2, .4])
    assert stable == ["", "", "Closed_Fist"]


def test_missing_video_clock_reports_error_and_releases_file(monkeypatch):
    from unittest.mock import Mock
    from gesture_hand import vision
    from gesture_hand.mapping import Observation
    frame = np.zeros((8, 8, 3), np.uint8)
    cap, recognizer = Mock(), Mock()
    cap.read.side_effect = [(True, frame)] * 2
    cap.get.return_value = float("nan")
    recognizer.recognize.side_effect = lambda frame, stamp, hand: (Observation(stamp, False), frame)
    monkeypatch.setattr(vision, "Recognizer", lambda: recognizer)
    monkeypatch.setattr(cv2, "VideoCapture", lambda *args: cap)
    received = []
    VisionWorker({"hand": "Any"}, lambda obs, *_: received.append(obs), "video", "fake.avi").run()
    assert "时间戳和帧率" in received[-1].reason and received[-1].simulated
    cap.release.assert_called_once()
