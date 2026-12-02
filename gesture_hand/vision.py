from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import replace

import cv2
import numpy as np

from .config import ROOT
from .mapping import Observation, bend_features
from .thumb import palm_thumb_direction

LOG = logging.getLogger(__name__)
MODEL = ROOT / "models" / "gesture_recognizer.task"
CONNECTIONS = ((0, 1), (1, 2), (2, 3), (3, 4), (0, 5), (5, 6), (6, 7), (7, 8),
               (5, 9), (9, 10), (10, 11), (11, 12), (9, 13), (13, 14), (14, 15),
               (15, 16), (13, 17), (0, 17), (17, 18), (18, 19), (19, 20))


class Recognizer:
    def __init__(self):
        import mediapipe as mp
        from mediapipe.tasks.python import vision
        self.mp = mp
        options = vision.GestureRecognizerOptions(
            # Some Windows builds cannot open non-ASCII paths in the C++ layer.
            base_options=mp.tasks.BaseOptions(model_asset_buffer=MODEL.read_bytes()),
            running_mode=vision.RunningMode.VIDEO, num_hands=2,
            min_hand_detection_confidence=0.6, min_hand_presence_confidence=0.6,
            min_tracking_confidence=0.6)
        self.task = vision.GestureRecognizer.create_from_options(options)
        self.timestamp = -1

    def recognize(self, image, captured, selected="Any"):
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        self.timestamp = max(self.timestamp + 1, int(captured * 1000))
        result = self.task.recognize_for_video(self.mp.Image(image_format=self.mp.ImageFormat.SRGB, data=rgb), self.timestamp)
        candidates = [i for i, h in enumerate(result.handedness)
                      if h and (selected == "Any" or h[0].category_name == selected) and h[0].score >= 0.6]
        if len(candidates) != 1:
            reason = "多只手：请选择左手或右手" if len(candidates) > 1 else "未检测到所选手"
            return Observation(captured, False, reason=reason), image
        i = candidates[0]
        points = result.hand_world_landmarks[i]
        try:
            coordinates = np.asarray([(p.x, p.y, p.z) for p in points])
            features = bend_features(coordinates)
        except ValueError as exc:
            return Observation(captured, False, reason=str(exc)), image
        category = result.gestures[i][0] if result.gestures and result.gestures[i] else None
        hand = result.handedness[i][0].category_name
        obs = Observation(captured, True, features, category.category_name if category else "None",
                          category.score if category else 0., hand, "",
                          thumb_direction=palm_thumb_direction(coordinates, hand))
        display = image.copy()
        height, width = display.shape[:2]
        xy = [(int(p.x * width), int(p.y * height)) for p in result.hand_landmarks[i]]
        for a, b in CONNECTIONS:
            cv2.line(display, xy[a], xy[b], (140, 170, 45), 2, cv2.LINE_AA)
        for x, y in xy:
            cv2.circle(display, (x, y), 4, (50, 135, 245), -1, cv2.LINE_AA)
        return obs, display

    def close(self):
        self.task.close()


def _video_time(cap, previous):
    """Use presentation time, with nominal frame duration for unavailable or stalled timestamps."""
    stamp = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.
    if np.isfinite(stamp) and stamp >= 0 and (previous is None or stamp > previous):
        return stamp
    if previous is None:
        return 0.
    fps = cap.get(cv2.CAP_PROP_FPS)
    if np.isfinite(fps) and fps > 0:
        return previous + 1. / fps
    raise ValueError("录像缺少有效时间戳和帧率，无法判断手势保持时长")


class VisionWorker:
    """One capture thread; replaces the latest frame instead of queueing frames."""
    def __init__(self, config, callback, source="camera", video_path=None):
        self.config = config.copy()
        self.callback = callback
        self.source, self.video_path = source, video_path
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True, name="hand-vision")

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()

    def run(self):
        cap = recognizer = None
        try:
            if self.source not in ("camera", "video"):
                raise ValueError("请选择相机或录像")
            recognizer = Recognizer()
            if self.source == "video":
                cap = cv2.VideoCapture(str(self.video_path))
            else:
                backend = cv2.CAP_DSHOW if os.name == "nt" else cv2.CAP_ANY
                cap = cv2.VideoCapture(int(self.config["camera"]), backend)
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(self.config["width"]))
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(self.config["height"]))
            if not cap.isOpened():
                raise RuntimeError("无法打开图像源；检查相机编号及是否被其他程序占用")
            count, start = 0, time.monotonic()
            graph_failures = 0
            media_time = None
            while not self.stop_event.is_set():
                ok, image = cap.read()
                captured = time.monotonic()
                if self.stop_event.is_set():
                    return
                if not ok:
                    if self.source == "video":
                        # read(False) alone cannot distinguish EOF from decode failure.
                        total = cap.get(cv2.CAP_PROP_FRAME_COUNT)
                        if count == 0:
                            raise RuntimeError("未读到有效视频帧，请检查文件或编码格式")
                        if np.isfinite(total) and total > 0:
                            if count < total:
                                # The container count is metadata, not a promise: a
                                # shortfall may be a truncated file or an inaccurate
                                # header. Say so instead of claiming success or failure.
                                reason = (f"视频在读到 {count}/{int(total)} 帧后结束，"
                                          "可能提前结束或容器帧数不准，预览已停止")
                                LOG.warning(reason)
                            else:
                                reason = "视频播放完毕，预览已停止"
                                LOG.info(reason)
                        else:
                            reason = "视频读取已结束，无法确认是否完整播放；预览已停止"
                            LOG.warning(reason)
                        self.callback(Observation(captured, False, reason=reason,
                                                  simulated=True, source="video"), None, 0.)
                        return
                    raise RuntimeError("摄像头读帧失败，已停止识别")
                if self.source == "video":
                    media_time = _video_time(cap, media_time)
                image = cv2.flip(image, 1)
                try:
                    model_time = captured if media_time is None else media_time
                    obs, display = recognizer.recognize(image, model_time, self.config["hand"])
                except RuntimeError as exc:
                    # MediaPipe's VIDEO-mode graph intermittently aborts with an
                    # internal packet-ownership error (library-side; our calls are
                    # single-threaded with strictly increasing timestamps). Rebuild
                    # the recognizer and keep the preview alive; only repeated
                    # failures right after a rebuild give up.
                    graph_failures += 1
                    if graph_failures > 2:
                        raise
                    LOG.warning("识别器内部错误，重建后继续（第%d次）：%s", graph_failures, exc)
                    try:
                        recognizer.close()
                    except Exception:
                        LOG.exception("关闭异常识别器未成功")
                    recognizer = Recognizer()
                    continue
                graph_failures = 0
                obs = replace(obs, captured=captured, media_seconds=media_time,
                              simulated=self.source == "video", source=self.source)
                count += 1
                self.callback(obs, display, count / max(0.001, time.monotonic() - start))
        except Exception as exc:
            LOG.exception("视觉源停止")
            self.callback(Observation(time.monotonic(), False, reason=str(exc),
                                      simulated=self.source == "video", source=self.source), None, 0.)
        finally:
            if cap is not None:
                cap.release()
            if recognizer is not None:
                recognizer.close()
