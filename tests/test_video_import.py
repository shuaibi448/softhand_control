import io
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from gesture_hand.video_import import MAX_VIDEO_BYTES, receive_video
from gesture_hand.mapping import Observation
from gesture_hand.ui import Backend


@pytest.fixture
def video_bytes(tmp_path):
    path = tmp_path / "test.avi"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 10, (64, 48))
    assert writer.isOpened()
    for _ in range(3):
        writer.write(np.zeros((48, 64, 3), dtype=np.uint8))
    writer.release()
    return path.read_bytes()


def test_browser_video_import_is_decodable_and_filename_cannot_escape_folder(tmp_path, video_bytes):
    folder = tmp_path / "imports"
    path = receive_video(io.BytesIO(video_bytes), len(video_bytes), "../../外部/录像.AVI", folder)
    assert path.parent == folder and path.suffix == ".avi"
    assert path.read_bytes() == video_bytes
    assert not list(folder.glob("*.part"))


@pytest.mark.parametrize("length", [0, -1, MAX_VIDEO_BYTES + 1, True])
def test_import_size_is_checked_before_creating_files(tmp_path, length):
    folder = tmp_path / "imports"
    with pytest.raises(ValueError, match="512 MB"):
        receive_video(io.BytesIO(b"x"), length, "test.mp4", folder)
    assert not folder.exists()


def test_unsupported_extension_is_rejected_before_writing(tmp_path):
    with pytest.raises(ValueError, match="视频文件"):
        receive_video(io.BytesIO(b"x"), 1, "test.txt", tmp_path / "imports")
    assert not (tmp_path / "imports").exists()


def test_truncated_import_keeps_partial_and_does_not_return_a_video(tmp_path):
    folder = tmp_path / "imports"
    with pytest.raises(ValueError, match="中断"):
        receive_video(io.BytesIO(b"abc"), 100, "test.avi", folder)
    partial, = folder.iterdir()
    assert partial.name.endswith(".part") and partial.read_bytes() == b"abc"


def test_invalid_video_data_is_not_accepted(tmp_path):
    with pytest.raises(ValueError, match="有效视频画面"):
        receive_video(io.BytesIO(b"invalid data"), 12, "test.avi", tmp_path / "imports")


def preview_backend(obs, running):
    worker = Mock()
    worker.thread.is_alive.return_value = running
    return SimpleNamespace(_obs_lock=threading.Lock(), _latest_obs=obs,
                           _latest_fps=20., _latest_jpeg=b"frame", preview_running=True, vision=worker)


def test_finished_recording_shows_end_reason_instead_of_waiting_for_camera():
    obs = Observation(time.monotonic(), False, reason="视频播放完毕，预览已停止", source="video", simulated=True)
    result = Backend.preview_state(preview_backend(obs, False))
    assert not result["running"] and result["gesture_label"] == "录像识别已结束"
    assert "视频播放完毕" in result["score_text"]


def test_real_recording_is_labelled_as_recording_instead_of_demo():
    obs = Observation(time.monotonic(), True, gesture="Thumb_Up", score=.9, hand="Right", source="video", simulated=True)
    result = Backend.preview_state(preview_backend(obs, True))
    assert result["running"] and result["gesture_label"] == "拇指向上"
    assert result["score_text"].startswith("录像识别")
    assert "不用于实机跟随" in result["signal_text"]
