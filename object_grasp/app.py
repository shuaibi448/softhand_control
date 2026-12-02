"""本地抓取工作台。相机由操作者开启，执行抓取姿态前须连接 HLS 控制器并确认目标。"""
from __future__ import annotations

import argparse
import base64
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

from .actions.backends import serial_ports
from .actions.llm_bridge import LLMClient
from .trials import Trials, export_trial_bundle, export_trial_record, field, live_target, trial_mode, write_new_trial_json
from .hand_bench import HandBench, HAND_DEBUG_ACTIONS
from .role_geometry import approve as approve_role_fit
from .core import PlaneCalibration, appearance, detect
from .yolo_bridge import YoloBridge, validate_options
from .capabilities import HandCapabilities
from .dual import DualSession
from .recording import FrameRecording
from .intrinsics import Intrinsics
from .cameras import CameraDiscovery, CameraPreferences
from .resolution import validate_resolution, request_resolution, verify_resolution
from .framerate import validate_fps
from .capture_format import validate_pixel_format, request_pixel_format, reported_pixel_format
from .recording_review import RecordingReview
from .calibration_review import CalibrationReview
from .grasp_replay import open_offline_sample, replay_grasp, review_grasp_evidence, sync_trial_events

ROOT = Path(__file__).resolve().parents[1]
WEB = Path(__file__).with_name("web")
LOG = logging.getLogger(__name__)


class Workbench:
    def __init__(self, enable_modules=True):
        self.lock = threading.RLock()
        self.command_lock = threading.RLock()
        self.replay_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.worker = None
        self.epoch = 0
        self.track_revision = 0
        self.source = "none"
        self.camera = None
        self.running = False
        self.colour = "red"
        self.calibration = None
        self.calibration_revision = 0
        self.plane_confirmed = False
        self.size = (0, 0)
        self.frame = None
        self.frame_stamp = None
        self.jpeg = None
        self.sequence = 0
        self.observation = None
        self.stable_since = None
        self.anchor = None
        self.events = deque(maxlen=300)
        self.event_seq = 0
        self.error = ""
        self.closed = False
        self.token = secrets.token_urlsafe(24)
        self.detector = 'hsv'
        self.target_class = 'bottle'
        self.camera_calibration = ''
        self.marker_size = None
        self.markers = []
        self.classes = []
        self.detector_bridge = None
        self.video_path = ''
        self.role_label = ''
        self.role_geometry = None
        self.geometry_observation = None
        self.playback_fps = 20.
        self.wall_stamp = None
        self.media_position_ms = None
        self.recorder = None
        self.requested_resolution = ''
        self.actual_camera_size = None
        self.requested_fps = 0.
        self.driver_fps = None
        self.requested_pixel_format = ''
        self.driver_pixel_format = None
        self.frame_times = deque(maxlen=240)
        self.capabilities = HandCapabilities(ROOT / 'config/hand_capabilities.json') if enable_modules else None
        self.dual = DualSession(lambda: Workbench(enable_modules=False), ROOT / 'logs/object_grasp/dual_sessions') if enable_modules else None
        self.intrinsics = Intrinsics(ROOT / 'logs/object_grasp/calibration_sessions', self.calibration_frame) if enable_modules else None
        self.cameras = CameraDiscovery() if enable_modules else None
        self.camera_preferences = CameraPreferences(ROOT / 'config/camera_preferences.json') if enable_modules else None
        self.calibration_review = CalibrationReview(self.intrinsics, self.camera_preferences) if enable_modules else None
        self.hand_bench = HandBench() if enable_modules else None
        self.hand_fault = ''
        self.trials = Trials(ROOT / 'logs/object_grasp/physical_trials') if enable_modules else None
        self.trial_recorders = []
        self.template_decision = None
        self.llm = LLMClient(base_url=os.environ.get('GRASP_LLM_URL', 'http://127.0.0.1:8321'))

    def calibration_frame(self, role):
        if role not in ('single', 'palm', 'elbow'):
            raise ValueError('请选择单路、手心或手肘 / Select single, palm or elbow')
        stream = self if role == 'single' or (self.running and role == self.role_label) else self.dual.streams[role]
        with stream.lock:
            if stream.source != 'camera' or not stream._frame_fresh(time.monotonic()) or stream.frame is None:
                raise ValueError('该来源需要真实相机的新鲜画面 / A fresh physical camera frame is required')
            return stream.frame.copy(), dict(camera=stream.camera, epoch=stream.epoch,
                sequence=stream.sequence, received_monotonic=stream.frame_stamp,
                received_wall_time=stream.wall_stamp, role=role)

    def event(self, text):
        self.event_seq += 1
        self.events.append({"seq": self.event_seq, "time": datetime.now().astimezone().isoformat(timespec="seconds"), "text": text})

    def halt(self):
        with self.lock:
            self.stop_event.set()
            self.epoch += 1
            self.running = False
            self.calibration = None
            self.plane_confirmed = False
            self.observation = None
            self.stable_since = None
            self.anchor = None
            self.jpeg = None
            self.frame = None
            self.frame_stamp = None
            self.frame_times.clear()
            self.wall_stamp = None
            self.media_position_ms = None
            self.stop_recording('preview_stopped')
            self.size = (0, 0)
            worker = self.worker
            bridge = self.detector_bridge
            self.markers = []
        if bridge:
            bridge.close()
        if worker and worker is not threading.current_thread():
            worker.join(timeout=1)

    def start(self, source, camera=0, detector='hsv', target_class='bottle', camera_calibration='', marker_size=None, calibration_confirmed=False, video_path='', resolution='', fps=0, pixel_format='', camera_role=None):
        resolution = validate_resolution(resolution)
        fps = validate_fps(fps)
        pixel_format = validate_pixel_format(pixel_format)
        if source == 'camera' and self.cameras and self.cameras.snapshot()['running']:
            raise ValueError('相机检测尚未结束，请先等待或取消检测')
        if source not in ("camera", "video"):
            raise ValueError("请选择真实相机或录像 / Invalid source")
        if source == "camera" and (type(camera) is not int or not 0 <= camera <= 32):
            raise ValueError("相机编号须为0～32的整数 / Camera index must be 0–32")
        if self.camera_preferences:
            bindings = self.camera_preferences.settings['bindings']
            bound_role = next((r for r, b in bindings.items() if source == 'camera' and b['camera'] == camera), '')
            if camera_role is not None and (not bound_role or bound_role != camera_role):
                raise ValueError('所选角色与设备编号不匹配，请先在相机设置中绑定')
        marker_size = validate_options(detector, target_class, camera_calibration, marker_size)
        if camera_calibration and calibration_confirmed is not True:
            raise ValueError('须确认标定对应当前物理相机与分辨率 / Confirm calibration matches this physical camera and resolution')
        if source == 'video':
            if not isinstance(video_path, str) or not video_path or Path(video_path).suffix.lower() not in ('.avi', '.mp4', '.mov', '.mkv', '.m4v') or not Path(video_path).is_file():
                raise ValueError('请填写已有本地录像路径 / Enter an existing local video path')
        if self.dual:
            self.dual.stop()
            if any(s.worker and s.worker.is_alive() for s in self.dual.streams.values()):
                raise ValueError('旧双路来源仍在释放，请稍后重试 / Previous dual streams are still releasing')
        self.halt()
        with self.lock:
            if self.closed:
                raise ValueError("工作台已关闭 / Workbench closed")
            if self.worker and self.worker.is_alive():
                raise ValueError("旧相机仍在释放，请稍后再试 / Previous camera is still releasing")
            self.stop_event = threading.Event()
            self.source = source
            if self.camera_preferences:
                self.role_label = bound_role
            self.requested_resolution = resolution if source == 'camera' else ''
            self.requested_fps = fps if source == 'camera' else 0.
            self.driver_fps = None
            self.requested_pixel_format = pixel_format if source == 'camera' else ''
            self.driver_pixel_format = None
            self.actual_camera_size = None
            self.camera = camera if source == "camera" else None
            self.video_path = str(Path(video_path).resolve()) if source == 'video' else ''
            self.detector, self.target_class = detector, target_class
            self.camera_calibration, self.marker_size = camera_calibration, marker_size
            self.classes, self.markers, self.detector_bridge = [], [], None
            self.recorder = None
            self.error = ""
            epoch, stop = self.epoch, self.stop_event
            self.running = True
            self.event(f"打开相机 {camera}" if source == "camera" else "打开录像回放")
            self.worker = threading.Thread(target=self._capture, args=(source, camera, epoch, stop), daemon=True)
            self.worker.start()

    def _capture(self, source, camera, epoch, stop):
        cap = None
        bridge = None
        try:
            if source in ("camera", 'video'):
                cap = cv2.VideoCapture(camera if source == 'camera' else self.video_path)
                if not cap.isOpened():
                    raise RuntimeError("无法打开相机；请核对连接与驱动 / Cannot open camera; check driver and connection")
                if source == 'camera':
                    request_pixel_format(cap, self.requested_pixel_format)
                    request_resolution(cap, self.requested_resolution)
                    if self.requested_fps:
                        cap.set(cv2.CAP_PROP_FPS, self.requested_fps)
                    self.driver_pixel_format = reported_pixel_format(cap)
                reported_fps = getattr(cap, 'get', lambda _: 0)(cv2.CAP_PROP_FPS)
                self.driver_fps = float(reported_fps) if np.isfinite(reported_fps) and reported_fps > 0 else None
                if source == 'video' and (not np.isfinite(reported_fps) or reported_fps <= 0):
                    raise ValueError('录像缺少有效帧率，无法按原节奏回放 / Video lacks a valid playback frame rate')
                self.playback_fps = float(reported_fps) if np.isfinite(reported_fps) and reported_fps > 0 else 20.
            if self.detector == 'yolo':
                bridge = YoloBridge(stop_event=stop)
                with self.lock:
                    if stop.is_set() or epoch != self.epoch:
                        return
                    self.detector_bridge = bridge
                    self.classes = list(bridge.classes)
                    self.event('YOLO CPU模型已载入 / YOLO CPU model loaded')
            while not stop.is_set():
                iteration_start = time.monotonic()
                inferred = None
                wall_time = None
                media_position = None
                if cap is not None:
                    ok, frame = cap.read()
                    received = time.monotonic()
                    wall_time = datetime.now().astimezone().isoformat(timespec='milliseconds')
                    if not ok or frame is None:
                        if source == 'video':
                            with self.lock:
                                if epoch == self.epoch:
                                    self.error = '录像回放已结束或解码中断 / Video playback ended or decoding stopped'
                                    self.event(self.error)
                            break
                        raise RuntimeError("相机取图失败 / Camera read failed")
                    if source == 'camera':
                        with self.lock:
                            if epoch == self.epoch:
                                self.actual_camera_size = [frame.shape[1], frame.shape[0]]
                        verify_resolution(frame, self.requested_resolution)
                    if source == 'video':
                        pos = cap.get(cv2.CAP_PROP_POS_MSEC)
                        media_position = float(pos) if np.isfinite(pos) and pos >= 0 else None
                    # 此处只能记录读帧完成的时刻，相机的实际曝光时刻未知。
                    if bridge:
                        inferred = bridge.detect(frame, self.target_class, camera, self.camera_calibration, self.marker_size)
                with self.lock:
                    if stop.is_set() or epoch != self.epoch:
                        break
                    now = received
                    self._ingest(frame, now, inferred, wall_time, media_position)
                if source == "video":
                    stop.wait(max(0., 1/self.playback_fps - (time.monotonic()-iteration_start)))
        except Exception as exc:
            with self.lock:
                if epoch == self.epoch and not stop.is_set():
                    LOG.exception("Source failed")
                    self.error = str(exc)
                    self.event(str(exc))
        finally:
            if bridge:
                bridge.close()
            if cap is not None:
                cap.release()
            with self.lock:
                if epoch == self.epoch:
                    self.running = False
                    self.stop_recording('source_ended')
                    self.observation = None
                    self.calibration = None

    def _ingest(self, frame, now, inferred=None, wall_time=None, media_position=None):
        self.frame_times.append(now)
        while self.frame_times and self.frame_times[0] < now - 2:
            self.frame_times.popleft()
        size = (frame.shape[1], frame.shape[0])
        if self.calibration and self.calibration.image_size != size:
            self.calibration = None
            self.plane_confirmed = False
            self.event("画面尺寸改变，标定已清除 / Resolution changed; calibration cleared")
        self.size = size
        candidates = inferred['candidates'] if inferred is not None else detect(frame, self.colour)
        self.markers = inferred.get('markers', []) if inferred is not None else []
        primary = candidates[0]['center'] if len(candidates) == 1 else None
        self.geometry_observation = self.role_geometry.measure(frame, primary) if self.role_geometry else None
        previous = self.observation
        self.observation = dict(candidates[0], count=len(candidates), stamp=now) if candidates else None
        if self.observation and len(candidates) == 1:
            self.observation['appearance'] = appearance(frame, self.observation['bbox'])
        if (self.observation and len(candidates) == 1 and previous and previous["count"] == 1
                and self.anchor is not None and np.linalg.norm(np.array(self.observation["center"]) - self.anchor) < 8
                and now - previous["stamp"] <= .8):
            pass
        else:
            self.track_revision += 1
            self.stable_since = now if self.observation and len(candidates) == 1 else None
            self.anchor = np.array(self.observation["center"]) if self.observation else None
        self.frame = frame.copy()
        self.wall_stamp = wall_time or datetime.now().astimezone().isoformat(timespec='milliseconds')
        self.media_position_ms = media_position
        if self.recorder and self.recorder.active:
            self.recorder.write(frame, now, self.wall_stamp, self.sequence+1, self.epoch, media_position)
        if self.calibration:
            cv2.polylines(frame, [self.calibration.points.astype(np.int32)], True, (220, 220, 220), 2)
        for item in candidates:
            x, y, w, h = item["bbox"]
            cv2.rectangle(frame, (x, y), (x + w, y + h), (255, 255, 255), 2)
            cv2.drawMarker(frame, tuple(map(round, item["center"])), (255, 255, 255), cv2.MARKER_CROSS, 12, 1)
            if item.get('label'):
                cv2.putText(frame, f"{item['label']} {item['confidence']:.2f}", (x, max(18, y-8)), cv2.FONT_HERSHEY_SIMPLEX, .6, (255, 255, 255), 2)
        for marker in self.markers:
            x, y = map(round, marker['center'])
            cv2.putText(frame, f"ID{marker['id']} {marker['distance_mm']:.1f}mm", (x, y), cv2.FONT_HERSHEY_SIMPLEX, .5, (255, 180, 220), 2)
        ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
        if not ok:
            raise RuntimeError("图像编码失败 / JPEG encoding failed")
        self.jpeg = base64.b64encode(jpeg).decode("ascii")
        self.frame_stamp = now
        self.sequence += 1

    def _frame_fresh(self, now):
        return self.running and self.frame_stamp is not None and 0 <= now - self.frame_stamp <= .8


    def _stable_duration(self):
        # 稳定时长按观测帧的时间戳计算，停在同一帧上等待不会增加时长。
        return max(0, self.observation["stamp"] - self.stable_since) if self.observation and self.stable_since is not None else 0

    def _fresh(self, now):
        return self._frame_fresh(now) and self.observation and 0 <= now - self.observation["stamp"] <= .8

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            fresh = bool(self._fresh(now))
            obs = dict(self.observation) if fresh else None
            location, reason = None, "未标定，仅像素坐标 / Uncalibrated: pixels only"
            if self.calibration and not self.plane_confirmed:
                reason = "请确认定位点位于标定平面 / Confirm the target point is coplanar"
            elif self.calibration and obs and obs["count"] == 1:
                try:
                    location = self.calibration.locate(obs["center"], self.size, self.epoch)
                    reason = "平面投影；需独立测点验证 / Planar projection; validate independently"
                except ValueError as exc:
                    reason = str(exc)
            elif self.calibration:
                reason = "等待唯一有效目标 / Waiting for one fresh target"
            stable = self._stable_duration() if fresh else 0
            state = {"token": self.token, "source": self.source, "camera": self.camera, "running": self.running,
                    'requested_resolution': self.requested_resolution, 'actual_camera_size': self.actual_camera_size,
                    'requested_fps': self.requested_fps, 'driver_fps': self.driver_fps,
                    'requested_pixel_format': self.requested_pixel_format, 'driver_pixel_format': self.driver_pixel_format,
                    'capture_fps': round((len(self.frame_times)-1)/(self.frame_times[-1]-self.frame_times[0]), 1)
                        if self._frame_fresh(now) and len(self.frame_times)>1 and self.frame_times[-1]>self.frame_times[0] else 0.,
                    'received_monotonic': self.frame_stamp, 'received_wall_time': self.wall_stamp,
                    'media_position_ms': self.media_position_ms, 'video_path': self.video_path,
                    'recording': self.recorder.snapshot() if self.recorder else None,
                    "epoch": self.epoch, "sequence": self.sequence, "colour": self.colour,
                    'detector': self.detector, 'target_class': self.target_class, 'model_classes': list(self.classes),
                    'camera_calibration': self.camera_calibration, 'marker_size_mm': self.marker_size,
                    'markers': [dict(m) for m in self.markers] if self._frame_fresh(now) else [],
                    "geometry": self.geometry_observation if self._frame_fresh(now) else None,
                    "frame_fresh": bool(self._frame_fresh(now)),
                    "frame_age_ms": round(max(0, now - self.frame_stamp) * 1000) if self.running and self.frame_stamp is not None else None,
                    "image_size": list(self.size), "jpeg": self.jpeg if self.running else None,
                    "observation": obs, "location": location, "location_reason": reason,
                    "stable_seconds": round(stable, 2),
                    "calibration": dict(self.calibration.summary(), revision=self.calibration_revision) if self.calibration else None,
                    "plane_confirmed": self.plane_confirmed,
                    "hardware_motion_available": bool(self.hand_bench and self.hand_bench.hand.connected and not self.hand_bench.latched), "error": self.error, "events": list(self.events)}
            if self.hand_bench:
                state['camera_preferences'] = dict(self.camera_preferences.settings, error=self.camera_preferences.error)
                state['camera_role'] = self.role_label or 'single'
                trial = self.trials.current
                state['physical_trial'] = {k: trial.get(k) for k in ('id','template','state','trial_mode')} if trial else None
                state['hand_bench'] = dict(self.hand_bench.snapshot(), fault=self.hand_fault)
            if self.capabilities:
                state['capabilities'] = self.capabilities.snapshot()
        if self.dual:
            state['dual'] = self.dual.snapshot()
        return state

    def _agent_observation(self):
        prefs = self.camera_preferences.settings if self.camera_preferences else {}
        preferred = prefs.get('role')
        binding = prefs.get('bindings', {}).get(preferred)
        if self.dual and self.dual.options:
            with self.dual.lock:
                role = preferred or 'elbow'
                main = self.dual.streams[role]._local_observation()
                support = self.dual.streams['elbow' if role == 'palm' else 'palm']._local_observation()
                if main['stream_running'] or support['stream_running']:
                    stamps = (main['frame_stamp'], support['frame_stamp'])
                    paired = all(v is not None for v in stamps) and abs(stamps[0]-stamps[1])*1000 <= self.dual.window_ms
                    matches = not preferred or binding and main['camera'] == binding['camera']
                    main['fresh'] = bool(main['fresh'] and support['frame_fresh'] and paired and matches)
                    main['support_view'] = support
                    main['spatially_fused'] = False
                    return main
        obs = self._local_observation()
        if preferred and (not binding or obs['role'] != preferred or obs['camera'] != binding['camera']):
            obs['fresh'] = False
        return obs

    def _local_observation(self):
        """返回当前相机的观测，包含图像像素坐标，以及平面标定可用时的平面坐标。"""
        with self.lock:
            now = time.monotonic()
            fresh = bool(self._fresh(now) and self.observation and self.observation.get('count') == 1)
            obs = self.observation if fresh else None
            location = None
            if fresh and self.calibration and self.plane_confirmed:
                try:
                    location = self.calibration.locate(obs['center'], self.size, self.epoch)
                except ValueError:
                    location = None
            return {'fresh': fresh, 'frame_fresh': bool(self._frame_fresh(now)),
                    'stream_running': self.running, 'role': self.role_label or 'single',
                    'frame_stamp': self.frame_stamp, 'frame_sequence': self.sequence,
                    'stream_epoch': self.epoch, 'source': self.source, 'camera': self.camera,
                    'instance': [self.role_label, self.epoch, self.track_revision],
                    'camera_calibration': self.camera_calibration,
                    'plane_revision': self.calibration_revision, 'detector': self.detector,
                    'plane': self.calibration.summary() if self.calibration and self.plane_confirmed else None,
                    'markers': list(self.markers) if self._frame_fresh(now) else [],
                    'video_path': self.video_path,
                    'recording_path': str(self.recorder.folder) if self.recorder and self.recorder.active else None,
                    'geometry': self.geometry_observation if self._frame_fresh(now) else None,
                    'appearance': obs.get('appearance') if obs else None,
                    'shape': obs.get('shape') if obs else None,
                    'bbox': obs.get('bbox') if obs else None,
                    'target_id': (obs.get('label') or obs.get('colour')) if obs else None,
                    'pixel': list(obs['center']) if obs else None,
                    'location': dict(location) if location else None,
                    'stable_seconds': self._stable_duration() if fresh else 0.,
                    'image_size': list(self.size)}

    def _agent_scene(self):
        """为文本模型整理物体列表和标定状态，场景描述中不包含图像帧。"""
        obs = self._agent_observation()
        objects = []
        if obs['fresh'] and obs['target_id']:
            entry = {'id': obs['target_id'], 'pixel': obs['pixel'], 'stable_seconds': obs['stable_seconds']}
            if obs.get('location'):
                entry['plane_mm'] = [obs['location']['x_mm'], obs['location']['y_mm']]
                entry['plane_frame'] = obs['location'].get('frame')
            entry.update(shape=obs.get('shape'), geometry=obs.get('geometry'), instance=obs.get('instance'))
            objects.append(entry)
        calibration = 'none'
        if obs.get('plane'):
            calibration = 'measured_plane'
        support = obs.get('support_view')
        if support:
            support = {k: support.get(k) for k in ('role', 'fresh', 'pixel', 'target_id', 'geometry')}
        return {'source': obs['source'], 'role': obs['role'], 'detector': obs['detector'],
                'support_view': support, 'image_size': obs.get('image_size'),
                'objects': objects, 'calibration': calibration,
                'location_reason': '平面投影可用' if obs.get('location') else '无可用平面投影',
                'capabilities': self.capabilities.snapshot() if self.capabilities else None}

    def _trial_target_current(self):
        trial = self.trials.current
        if not trial:
            return False
        observed = trial.get('latest_observation', trial['observation'])
        current = self._agent_observation()
        return (live_target(current) and current['instance'] == observed['instance']
                and current['target_id'] == observed['target_id'])

    def _recommend_trial(self, args, obs):
        return self.trials.recommend(args, obs, self.hand_bench.poses, getattr(self.hand_bench.hand, 'base', {}))

    def _trial_rule_proposal(self, args, obs):
        if trial_mode(args) == 'holdout' and args.get('rule_decision_id'):
            self.trials.check_rule_decision(args, obs, self.hand_bench)
        proposal = self._recommend_trial(args, obs)
        if proposal.get('reason'):
            raise ValueError('留出物体规则拒判：' + proposal['reason'])
        if not proposal['template'] or proposal['template'] != args.get('template'):
            next_step = '请重新登记' if trial_mode(args) == 'holdout' else '请重新预览规则建议'
            raise ValueError('规则策略须使用当前有实测依据的推荐姿态，' + next_step)
        return proposal


    @staticmethod
    def _trial_recording_plan(obs, mode):
        if mode not in ('dedicated', 'reuse'):
            raise ValueError('请选择本场录像方式')
        support = obs.get('support_view')
        views = {obs['role']: obs, support['role']: support} if support else {'single': obs}
        return {'mode': mode, 'existing': {role: view.get('recording_path') for role, view in views.items()}}

    def _record_trial_views(self, ident, camera_role_epochs, obs, plan):
        role = obs['role']
        dual_capture = 'support_view' in obs
        streams = self.dual.streams if dual_capture else {'single': self}
        paths = {}
        for name, stream in streams.items():
            with stream.lock:
                existing = str(stream.recorder.folder) if stream.recorder and stream.recorder.active else None
                if existing != plan['existing'][name]:
                    raise ValueError('录像状态已变化，请重新预览')
                if existing and plan['mode'] == 'dedicated':
                    stream.stop_recording('continued_in_dedicated_trial')
                if not (stream.recorder and stream.recorder.active):
                    stream.start_recording(self.trials.root / ident / name,
                                           camera_role_epochs=camera_role_epochs if dual_capture else None,
                                           trial_identity=(ident, name))
                    self.trial_recorders.append((stream, stream.recorder))
                paths[name] = str(stream.recorder.folder)
        self.trials.event('recordings', paths)
        if dual_capture:
            self.trials.event('capture_settings', {'primary_role': role, 'roles': self.dual.recording_options(), 'window_ms': self.dual.window_ms})

    def _start_physical_grasp(self, args):
        name = field(args, 'template')
        # 操作者查看预览期间，目标、录像归属或舵机基准都可能变化，执行前要重新生成计划比对。
        plan = self._preview_physical_grasp(dict(args, name=name))['plan']
        if args.get('confirmed') is not True or args.get('reviewed') != plan:
            raise ValueError('请重新预览并确认本次实物目标位置和录像归属')

        # 登记试验时核对目标和录像归属，下发时用剩余的姿态参数与手部控制器再次核对。
        pose = plan.copy()
        observation = pose.pop('observation')
        recording = pose.pop('recording')
        self._start_trial(dict(args, expected_observation=observation,
                               recording_mode=recording['mode'], expected_recording=recording))
        try:
            self._play_hand_pose(dict(args, name=name, reviewed=pose))
        except Exception as exc:
            self._end_trial('unknown', '执行未通过核验：' + str(exc))
            raise
        return {'trial': self.trials.current}

    def _preview_physical_grasp(self, args):
        obs = self._agent_observation()
        if trial_mode(args) == 'holdout' and args.get('policy') == 'rule':
            self._trial_rule_proposal(args, obs)
            if not args.get('rule_decision_id'):
                raise ValueError('请先登记正式规则判定')
        role = self.camera_preferences.settings['role']
        if role:
            binding = self.camera_preferences.settings['bindings'].get(role)
            if not binding or obs['role'] != role or obs['camera'] != binding['camera']:
                raise ValueError('请绑定并打开所选角色的真实相机，再预览抓取')
        if not live_target(obs) or obs['stable_seconds'] < .5:
            raise ValueError('请打开真实相机并等待唯一目标稳定')
        preview = self.hand_bench.action('hand_preview', {'name': field(args, 'name')})
        preview['plan']['observation'] = {k: obs[k] for k in ('role','camera','target_id','instance')}
        preview['plan']['recording'] = self._trial_recording_plan(obs, args.get('recording_mode', 'dedicated'))
        return preview

    def _start_trial(self, args):
        mode = trial_mode(args)
        if mode == 'holdout' and args.get('policy') not in ('fixed', 'rule'):
            raise ValueError('留出物体试验仅支持固定模板或规则选指')
        obs = self._agent_observation()
        expected = args.get('expected_observation')
        if expected is not None and expected != {k: obs[k] for k in ('role','camera','target_id','instance')}:
            raise ValueError('确认期间目标已改变，请重新预览')
        recording = self._trial_recording_plan(obs, args.get('recording_mode', 'reuse'))
        if 'expected_recording' in args and args['expected_recording'] != recording:
            raise ValueError('录像状态已变化，请重新预览')
        decision = self.template_decision
        if args.get('policy') == 'llm':
            if (not decision or decision['trial'] is not None or decision['action'] != 'use_template'
                    or decision['instance'] != obs['instance'] or decision['template'] != args.get('template')
                    or decision['connection'] != self.hand_bench.connection_id
                    or decision['targets'] != self.hand_bench.poses.get(args.get('template'))):
                raise ValueError('请先让模型对当前实物和模板生成建议')
        proposal = self._trial_rule_proposal(args, obs) if args.get('policy') == 'rule' else None
        doc = self.trials.start(args, obs, self.hand_bench, proposal=proposal)
        try:
            epochs = args.get('camera_role_epochs')
            self._record_trial_views(doc['id'], epochs if isinstance(epochs, dict) else {}, obs, recording)
            if args.get('policy') == 'llm':
                self.trials.event('model_proposal', decision)
            elif args.get('policy') == 'rule':
                self.trials.event('rule_proposal', proposal)
        except Exception:
            self._end_trial('unknown', '开始录像或保存试验依据失败')
            raise
        return {'trial': self.trials.current}

    def _play_hand_pose(self, args):
        trial = self.trials.current
        check_target = None
        if trial:
            if args.get('name') != trial['template']:
                raise ValueError('姿态与当前台架试验模板不一致')
            attempts = sum(event['kind'] == 'hand_play' for event in trial['events'])
            if attempts > trial['retry_limit']:
                raise ValueError('已达到本次试验的重试上限')
            if trial['policy'] == 'llm':
                decision = self.template_decision or {}
                expected = 'retry' if attempts else 'use_template'
                if (decision.get('action') != expected or decision.get('template') != trial['template']
                        or (attempts and decision.get('trial') != trial['id'])):
                    raise ValueError('请先取得当前阶段的有效模型建议')
            check_target = self._trial_target_current
            if not check_target():
                raise ValueError('试验目标已变化，须重新观察')

        try:
            result = self.hand_bench.action('hand_play', args, check_target)
        except Exception as exc:
            self._record_hand_error('hand_play', exc)
            raise
        threading.Thread(target=self._monitor_hand, args=(self.hand_bench.pending,), daemon=True).start()
        try:
            self.trials.event('hand_play', {'name': args.get('name'), 'response': result})
        except Exception:
            # 写记录时指令已经发出，手可能已动。先停手，实物抓取入口随后将该次试验记为未知。
            self.hand_bench.stop()
            raise
        self.template_decision = None
        return result

    def _record_hand_error(self, action, exc):
        self.hand_fault = str(exc)
        self.trials.event('hand_error', {'action': action, 'detail': self.hand_fault,
                                         'stopped': self.hand_bench.latched})

    def _end_trial(self, outcome, notes, dropped=None, retries=0, interventions=None):
        self.trials.validate_finish(outcome, retries, interventions, dropped=dropped)
        errors = []
        for stream, recorder in self.trial_recorders:
            with stream.lock:
                if stream.recorder is recorder:
                    try:
                        stream.stop_recording('trial_finished')
                    except OSError as exc:
                        errors.append(str(exc))
        if errors:
            raise OSError('\n'.join(errors))
        self.trial_recorders.clear()
        paths = next((event['data'] for event in self.trials.current['events'] if event['kind']=='recordings'), {})
        quality = {}
        for role, path in paths.items():
            stream = self.dual.streams[role] if role in ('palm','elbow') else self
            with stream.lock:
                if stream.recorder and str(stream.recorder.folder) == path:
                    quality[role] = stream.recorder.snapshot()
                else:
                    report = Path(path) / 'recording.json'
                    quality[role] = json.loads(report.read_text(encoding='utf-8')) if report.is_file() else {'path': path, 'frames': None}
        if paths:
            self.trials.event('recording_status', quality)
        return self.trials.finish(outcome, notes, dropped, retries, interventions)

    def _plan_hand_template(self, args):
        with self.command_lock:
            if self.closed or not self.hand_bench:
                raise ValueError('抓取工作台已关闭')
            reference = self._agent_observation()
            if not live_target(reference):
                raise ValueError('模型建议需要当前真实相机的有效目标')
            scene = self._agent_scene()
            # 模型只能在本次连接已采集的姿态中选择，重连后基准可能改变。
            connection_id = self.hand_bench.connection_id
            poses = {name: dict(deltas) for name, deltas in self.hand_bench.poses.items()}
            run = self.trials.current
            ident = run['id'] if run else None
            feedback = {'operator_observation': field(args, 'notes', False), 'tactile_live': False}
            if run:
                feedback.update(criterion=run['criterion'], events=run['events'][-8:])
                poses = {k:v for k,v in poses.items() if k == run['template']}
            else:
                feedback.update(criterion=field(args, 'criterion'), object_id=field(args, 'object_id'))
            attempts = sum(e['kind']=='hand_play' for e in run['events']) if run else 0
            feedback['attempts'] = attempts
            retry_allowed = bool(run and 0 < attempts <= run['retry_limit'])
            if run and attempts > run['retry_limit']:
                poses = {}
            revision = len(run['events']) if run else 0
        decision = self.llm.plan_template(scene, poses, feedback, retry_allowed)
        with self.command_lock:
            current = self._agent_observation()
            active = self.trials.current
            if (self.closed or self.hand_bench.connection_id != connection_id or (active and active['id']) != ident or
                    (active and len(active['events']) != revision) or
                    current['instance'] != reference['instance'] or
                    (decision['template'] and (not live_target(current) or
                     self.hand_bench.poses.get(decision['template']) != poses.get(decision['template'])))):
                raise ValueError('决策期间试验、目标或模板已改变，请重新观察')
            self.template_decision = dict(decision, instance=current['instance'], trial=ident, connection=connection_id,
                                          targets=poses.get(decision['template']), scene=scene)
            self.trials.event('model_proposal', self.template_decision)
            return {'decision':decision}

    def _monitor_hand(self, command):
        while True:
            time.sleep(.1)
            with self.command_lock:
                if self.closed or self.hand_bench.pending is not command:
                    return
                try:
                    if command.get('owner') and time.monotonic() > self.hand_bench.owner_deadline:
                        self.hand_bench.stop()
                        raise ValueError('操作者页面心跳超时，已关力矩')
                    if self.trials.current and not self._trial_target_current():
                        self.hand_bench.stop()
                        raise ValueError('执行中失去试验目标，已关力矩')
                    self.hand_bench.check_motion()
                    if self.hand_bench.pending is None:
                        self.event('手部姿态到位，已读回位置与运动状态')
                        self.trials.event('position_confirmed', {'template': command['name'], 'target': command['targets'],
                                                                 'readback': self.hand_bench.last_readings})
                except Exception as exc:
                    self.hand_fault = str(exc)
                    self.event('手部回读异常：' + self.hand_fault)
                    self.trials.event('servo_fault', {'detail': self.hand_fault})
                    return


    def start_recording(self, folder, *, camera_role_epochs=None, trial_identity=None):
        with self.lock:
            if not self._frame_fresh(time.monotonic()):
                raise ValueError('没有新鲜画面，不能开始录像 / Fresh frames required for recording')
            if self.recorder and self.recorder.active:
                raise ValueError('当前来源正在录像 / Stream is already recording')
            if self.recorder:
                self.recorder.close()
            role_check = None
            if camera_role_epochs is not None and self.source == 'camera':
                epoch = camera_role_epochs.get(self.role_label)
                role_check = {'camera': self.camera, 'checked': type(epoch) is int and epoch == self.epoch}
            self.recorder = FrameRecording(folder, self.source, self.playback_fps, camera_role_check=role_check,
                                           trial_identity=trial_identity)

    def stop_recording(self, reason='user_stopped'):
        with self.lock:
            if self.recorder:
                self.recorder.close(reason)

    def action(self, action, args):
        if action == 'trial_model_plan':
            if trial_mode(args) == 'holdout':
                raise ValueError('留出物体试验仅支持固定模板或规则选指')
            return self._plan_hand_template(args)
        if action == 'hand_estop' and self.hand_bench:
            self.hand_bench.inhibit.set()
        if action == 'trial_recommend' and self.trials:
            with self.command_lock:
                if self.closed:
                    raise ValueError('工作台已关闭')
                hand = self.hand_bench
                connection = hand.connection_id
                obs = self._agent_observation()
                poses = {name: dict(values) for name, values in hand.poses.items()}
                bases = dict(getattr(hand.hand, 'base', {}))
                revision = self.trials.history_revision
            proposal = self.trials.recommend(args, obs, poses, bases)
            with self.command_lock:
                current = self._agent_observation()
                if (self.closed or connection != hand.connection_id or poses != hand.poses
                        or bases != getattr(hand.hand, 'base', {}) or revision != self.trials.history_revision
                        or proposal.get('template') and (hand.inhibit.is_set() or not current.get('fresh')
                            or current.get('instance') != obs.get('instance')
                            or current.get('target_id') != obs.get('target_id'))):
                    raise ValueError('推荐期间目标、连接、历史或模板已改变，请重新观察')
            return proposal
        uses_rule_history = (action in ('trial_register_rule_decision', 'trial_save_rule_non_execution')
                             or args.get('policy') == 'rule' and action in ('physical_start', 'trial_start')
                             or action == 'physical_preview' and args.get('policy') == 'rule'
                             and trial_mode(args) == 'holdout')
        if uses_rule_history and self.trials:
            revision = self.trials.history_revision
            # 先在命令锁外读历史，避免慢磁盘拖住急停。取得锁后再核对历史版本。
            with self.trials.historical_evidence():
                with self.command_lock:
                    if self.closed or revision != self.trials.history_revision:
                        raise ValueError('工作台或试验记录已改变，请重新核对')
                    return self._action(action, args)
        if action in ('grasp_flow_replay', 'grasp_flow_evidence', 'trial_sync_events', 'grasp_offline_sample',
                      'trial_report', 'trial_policy_comparison', 'trial_record', 'trial_review_rule_decision',
                      'trial_evaluation_objects', 'trial_holdout_preparation', 'trial_evaluate_holdout'):
            # 回放使用单独的锁，急停关力矩可以在历史记录读完前执行。
            with self.replay_lock:
                if self.closed:
                    raise ValueError('工作台已关闭 / Workbench closed')
                return self._action(action, args)
        with self.command_lock:
            if self.closed:
                raise ValueError('工作台已关闭 / Workbench closed')
            return self._action(action, args)

    def _action(self, action, args):
        if action == 'grasp_flow_replay':
            return replay_grasp(args.get('document'))
        if action == 'grasp_flow_evidence':
            return review_grasp_evidence(args.get('document'), args.get('event_number'), args.get('trial_path'))
        if action == 'trial_sync_events':
            return sync_trial_events(args)
        if action == 'grasp_offline_sample':
            return open_offline_sample(ROOT, practice=args.get('practice') is True)
        if action in ('camera_prefer', 'camera_bind') and self.camera_preferences:
            if self.trials.current or self.hand_bench.pending:
                raise ValueError('请先结束当前试验或手部动作，再更改相机')
            role = args.get('role')
            if role not in ('palm', 'elbow'):
                raise ValueError('请选择手心或手肘相机')
            if action == 'camera_prefer':
                self.camera_preferences.save(role)
            else:
                if 'binding' not in args:
                    raise ValueError('请提供相机绑定')
                self.camera_preferences.save(self.camera_preferences.settings['role'], binding_role=role, binding=args['binding'])
            self.template_decision = None
            return {}
        if action == 'cameras_scan':
            streams = [self] + (list(self.dual.streams.values()) if self.dual else [])
            if any(s.source == 'camera' and (s.running or (s.worker and s.worker.is_alive())) for s in streams):
                raise ValueError('请先停止正在使用的真实相机，再检测；当前画面不会被自动关闭')
            self.cameras.start(args.get('max_index', 3))
            return {}
        if action == 'cameras_cancel':
            self.cameras.stop()
            return {}
        if action in ('calibration_review_plan', 'calibration_review_check') and self.calibration_review:
            return {'review': self.calibration_review.save(action.removeprefix('calibration_review_'), args)}
        if action.startswith('intrinsics_'):
            if not self.intrinsics:
                raise ValueError('请使用主工作台 / Use the main workbench')
            task = action.removeprefix('intrinsics_')
            if task == 'new': return self.intrinsics.create(args)
            if task == 'resume': self.intrinsics.resume(args.get('id'), args.get('confirmed'))
            elif task == 'capture': self.intrinsics.capture()
            elif task == 'undo': self.intrinsics.select()
            elif task == 'select': self.intrinsics.select(args.get('id'), args.get('included'))
            elif task == 'solve': self.intrinsics.solve()
            elif task == 'export': return self.intrinsics.export()
            elif task == 'approve': return approve_role_fit(self.intrinsics, args)
            elif task == 'validation_capture': return self.intrinsics.validation.capture(self.intrinsics, args)
            elif task == 'validation_measure': return self.intrinsics.validation.measure(self.intrinsics, args)
            else: raise ValueError('未知标定操作 / Unknown calibration action')
            return {}
        if action.startswith('dual_'):
            if not self.dual:
                raise ValueError('此来源不是双路控制入口 / Not a dual control endpoint')
            if action == 'dual_start':
                options, _ = self.dual.validate(args.get('streams'), args.get('window_ms', 100))
                for role, binding in self.camera_preferences.settings['bindings'].items():
                    if options[role]['source'] == 'camera' and options[role]['camera'] != binding['camera']:
                        raise ValueError('双路设备编号与已保存的绑定不一致，请在相机设置中核对')
                if self.cameras.snapshot()['running'] and any(s.get('source') == 'camera' for s in args['streams'].values()):
                    raise ValueError('相机检测尚未结束，请先等待或取消检测')
                self.halt()
                if self.worker and self.worker.is_alive():
                    raise ValueError('旧来源仍在释放，请稍后重试 / Previous source is still releasing')
                self.dual.start(args['streams'], args.get('window_ms', 100))
            elif action == 'dual_stop':
                self.dual.stop(args.get('role'))
            elif action == 'dual_record':
                epochs = args.get('camera_role_epochs')
                return self.dual.start_recording(self.capabilities.snapshot(), epochs if isinstance(epochs, dict) else {})
            elif action == 'dual_record_stop':
                self.dual.stop_recording(session_only=True)
            else:
                raise ValueError('未知双路操作 / Unknown dual action')
            with self.lock:
                self.event(f'双相机会话 / Dual session: {action}')
            return {}
        if action == 'capabilities_save':
            with self.lock:
                return {'path': self.capabilities.configure_and_save(args.get('enabled_fingers'), args.get('note', ''))}
        if action == 'physical_preview' and self.trials:
            return self._preview_physical_grasp(args)
        if action == 'physical_start' and self.trials:
            return self._start_physical_grasp(args)
        if action.startswith('trial_') and self.trials:
            if action == 'trial_register_rule_decision':
                return {'decision': self.trials.register_rule_decision(args, self._agent_observation(), self.hand_bench)}
            if action == 'trial_save_rule_non_execution':
                return {'decision': self.trials.save_rule_non_execution(args)}
            if action == 'trial_reobserve':
                if self.hand_bench.pending or args.get('confirmed') is not True:
                    raise ValueError('须在静止时核对实物身份并确认')
                self.trials.reobserve(args.get('id'), self._agent_observation())
                self.template_decision = None
                return {'trial': self.trials.current}
            if action == 'trial_start':
                return self._start_trial(args)
            if action == 'trial_finish':
                if not self.trials.current or args.get('id') != self.trials.current['id']:
                    raise ValueError('试验编号与当前场次不一致，请核对后再登记')
                if self.hand_bench.pending:
                    raise ValueError('请等待手部运动结束或停止')
                return {'trial': self._end_trial(args.get('outcome'), field(args, 'notes', False),
                        args.get('dropped'), args.get('retries', 0), args.get('operator_interventions'))}
            if action == 'trial_attach_feedback':
                return self.trials.attach_feedback(args)
            if action == 'trial_preview_feedback':
                return {'batch': self.trials.feedback_batch(args)}
            if action == 'trial_report':
                return self.trials.report()
            if action == 'trial_policy_comparison':
                scope = args.get('scope', 'official')
                if scope not in ('official', 'test_only'):
                    raise ValueError('请选择正式记录或 TEST_ONLY')
                return self.trials.report(comparison_scope=scope)
            if action == 'trial_record':
                return self.trials.review(args.get('id'))
            if action == 'trial_review_rule_decision':
                return self.trials.review_rule_decision(args.get('id'))
            if action == 'trial_evaluation_objects':
                return self.trials.evaluation_objects()
            if action == 'trial_holdout_preparation':
                return self.trials.holdout_preparation(args)
            if action == 'trial_evaluate_holdout':
                return self.trials.evaluate_holdout(args)
            raise ValueError('未知试验操作')
        if action.startswith('hand_') and self.hand_bench:
            if action in ('hand_owner_ping', 'hand_owner_left'):
                command = self.hand_bench.pending
                if command and command.get('owner') and command['owner'] == args.get('owner'):
                    if action == 'hand_owner_left':
                        result = self.hand_bench.stop()
                        self.trials.event('operator_left', result)
                    else:
                        self.hand_bench.owner_deadline = time.monotonic() + 5.
                return {}
            if action == 'hand_ports':
                return {'ports': serial_ports()}
            if action in HAND_DEBUG_ACTIONS:
                if self.trials.current:
                    raise ValueError('当前台架试验尚未结束；请先完成或停止试验，再进行基准调试')
                return self.hand_bench.action(action, args)
            if action == 'hand_play':
                return self._play_hand_pose(args)
            try:
                result = self.hand_bench.action(action, args)
            except Exception as exc:
                if action in ('hand_estop', 'hand_disconnect'):
                    self._record_hand_error(action, exc)
                raise
            if action != 'hand_preview':
                self.trials.event(action, {'name': args.get('name'), 'response': result})
            if action in ('hand_disconnect', 'hand_estop'):
                self.template_decision = None
            if action == 'hand_disconnect' and self.trials.current:
                self._end_trial('unknown', '已断开控制器')
            if action in ('hand_connect', 'hand_estop'):
                self.hand_fault = ''
            return result
        if action == "start":
            source = args.get('source')
            preferred = self.camera_preferences.settings['role'] if self.camera_preferences and source == 'camera' else None
            role = args.get('camera_role', preferred if 'camera' not in args else None)
            if role not in (None, 'palm', 'elbow'):
                raise ValueError('请选择手心或手肘相机')
            binding = self.camera_preferences.settings['bindings'].get(role, {}) if self.camera_preferences else {}
            self.start(source, args.get('camera', binding.get('camera', 0)), args.get('detector', 'hsv'),
                       args.get('target_class', 'bottle'), args.get('camera_calibration', ''),
                       args.get('marker_size_mm'), args.get('calibration_confirmed', False), args.get('video_path', ''),
                       args.get('resolution', binding.get('resolution', '')), args.get('fps', binding.get('fps', 0)),
                       args.get('pixel_format', ''), role)
            return {}
        if action == "stop_preview":
            self.halt()
            return {}
        with self.lock:
            if self.closed:
                raise ValueError("工作台已关闭 / Workbench closed")
            if action == "colour":
                colour = args.get("colour")
                if colour not in ("red", "green", "blue"):
                    raise ValueError("无效目标颜色 / Invalid colour")
                self.colour = colour
                self.observation = None
                self.stable_since = self.anchor = None
            elif action == "calibrate":
                if not self._frame_fresh(time.monotonic()):
                    raise ValueError("画面未更新，请恢复画面后再标定 / Fresh frames required for calibration")
                if args.get("epoch") != self.epoch or args.get("image_size") != list(self.size):
                    raise ValueError("画面来源已改变，请重新选点 / Source changed; select points again")
                if args.get("plane_confirmed") is not True:
                    raise ValueError("须确认实测尺寸及平面约束")
                points, width, height = args.get("points"), args.get("width_mm"), args.get("height_mm")
                self.calibration = PlaneCalibration.create(points, width, height, self.size, self.epoch)
                self.calibration_revision += 1
                self.plane_confirmed = True
                self.event("已应用实测四点映射；精度待独立验证 / Measured mapping applied; accuracy unverified")
            elif action in ("check_point", "clear_checks"):
                if (not self.calibration or args.get("revision") != self.calibration_revision
                        or args.get("epoch") != self.epoch or args.get("image_size") != list(self.size)):
                    raise ValueError("标定已改变，请重新选择测点 / Mapping changed; select a new checkpoint")
                if not self._frame_fresh(time.monotonic()):
                    raise ValueError("请停止动作并恢复新鲜画面后再核验 / Stop motion and restore fresh frames before checking")
                if action == "clear_checks":
                    self.calibration.checks.clear()
                else:
                    result = self.calibration.check_point(args.get("pixel"), args.get("measured_mm"), self.size, self.epoch)
                    self.event(f"独立测点误差 / Checkpoint error: {result['error_mm']:.3f} mm")
            elif action == "clear_calibration":
                self.calibration = None
                self.plane_confirmed = False
                self.event("标定已清除 / Calibration cleared")
            elif action == "save_record":
                folder = ROOT / "logs" / "object_grasp"
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / ("run_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".json")
                record = self.snapshot()
                record.pop("token", None)
                record.pop("jpeg", None)
                if 'dual' in record:
                    for stream in record['dual']['streams'].values():
                        stream.pop('jpeg', None)
                record["saved_at"] = datetime.now().astimezone().isoformat()
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(record, stream, ensure_ascii=False, indent=2, allow_nan=False)
                self.event(f"记录已保存 / Saved: {path.name}")
                return {"path": str(path)}
            else:
                raise ValueError("未知操作 / Unknown action")
        return {}

    def close(self):
        with self.command_lock:
            if self.hand_bench and self.hand_bench.hand.connected:
                try:
                    self.hand_bench.disconnect()
                except Exception:
                    LOG.exception('退出时未能确认手部停止')
            if self.trials and self.trials.current:
                self._end_trial('unknown', '工作台退出')
            if self.cameras:
                self.cameras.close()
            with self.lock:
                self.closed = True
            if self.dual:
                self.dual.close()
            self.halt()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send(self, content, mime, status=200, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        try:
            self.end_headers()
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def json(self, document, status=200):
        self.send(json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def allowed(self):
        expected = f"127.0.0.1:{self.server.server_port}"
        return self.headers.get("Host") == expected and self.headers.get("Origin", f"http://{expected}") == f"http://{expected}"

    def do_GET(self):
        if not self.allowed():
            return self.json({"error": "Local page required"}, 403)
        path = urlparse(self.path).path
        if path == "/api/state":
            return self.json(self.server.workbench.snapshot())
        if path == '/api/intrinsics':
            query = parse_qs(urlparse(self.path).query)
            try:
                return self.json(self.server.workbench.intrinsics.snapshot(
                    live=query.get('live') == ['1'], preview_role=query.get('role', [None])[0],
                    scope=query.get('scope', [None])[0], group=query.get('group', [None])[0]))
            except (ValueError, KeyError, OSError) as exc:
                return self.json({'error': f'无法读取标定组：{exc}'}, 400)
        if path == '/api/intrinsics/validation':
            query = parse_qs(urlparse(self.path).query)
            parent = self.server.workbench.intrinsics
            try:
                return self.json(parent.validation.snapshot(parent, query.get('scope', [None])[0], query.get('group', [None])[0]))
            except (ValueError, KeyError, OSError) as exc:
                return self.json({'error': f'无法读取核验记录：{exc}'}, 400)
        if path == '/api/calibration-review':
            query = parse_qs(urlparse(self.path).query)
            review = self.server.workbench.calibration_review
            try:
                if 'group' in query:
                    return self.json(review.detail(query['role'][0], query['group'][0]))
                return self.json(review.overview())
            except (ValueError, KeyError, OSError) as exc:
                return self.json({'error': f'无法读取相机标定记录：{exc}'}, 400)
        if path == '/api/intrinsics/frame':
            query = parse_qs(urlparse(self.path).query)
            try:
                # 预览单独取帧，避免等待标定线程完成全分辨率角点检测。
                frame, meta = self.server.workbench.calibration_frame(query.get('role', ['single'])[0])
                ok, jpeg = cv2.imencode('.jpg', frame)
                if not ok:
                    raise ValueError('预览编码失败')
                return self.send(jpeg.tobytes(), 'image/jpeg', headers={
                    'X-Frame-Sequence': meta['sequence'], 'X-Frame-Epoch': meta['epoch']})
            except (ValueError, KeyError) as exc:
                return self.json({'error': str(exc)}, 409)
        if path == '/api/cameras':
            return self.json(self.server.workbench.cameras.snapshot())
        if path == '/api/recording-review/image':
            query = parse_qs(urlparse(self.path).query)
            try:
                review = self.server.recording_review
                mode = query.get('mode', [''])[0]
                reader = {'evidence': review.evidence_image, 'original': review.original_image}.get(mode, review.image)
                image = reader(query['id'][0], int(query['index'][0]), query['role'][0])
                return self.send(image, 'image/png', headers={'Cross-Origin-Resource-Policy': 'same-origin'})
            except (ValueError, KeyError, OSError) as exc:
                return self.json({'error': f'无法显示原图。请核对原录像：{exc}'}, 400)
        static = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "application/javascript; charset=utf-8"),
                  '/dual.js': ('dual.js', 'application/javascript; charset=utf-8'),
                  '/intrinsics.js': ('intrinsics.js', 'application/javascript; charset=utf-8'),
                  '/cameras.js': ('cameras.js', 'application/javascript; charset=utf-8'),
                  "/app.css": ("app.css", "text/css; charset=utf-8")}
        static['/validation.js'] = ('validation.js', 'application/javascript; charset=utf-8')
        static['/agent.js'] = ('agent.js', 'application/javascript; charset=utf-8')
        static['/recording-review.js'] = ('recording-review.js', 'application/javascript; charset=utf-8')
        static['/calibration-review.js'] = ('calibration-review.js', 'application/javascript; charset=utf-8')
        if path in static:
            name, mime = static[path]
            return self.send((WEB / name).read_bytes(), mime)
        return self.json({"error": "Not found"}, 404)

    def do_POST(self):
        if not self.allowed() or self.headers.get("X-Workbench-Token") != self.server.workbench.token:
            return self.json({"error": "Local session required"}, 403)
        if self.path not in ("/api/do", "/api/recording-review"):
            return self.json({"error": "Not found"}, 404)
        offline = self.path == "/api/recording-review"
        try:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("Expected JSON")
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 16384:
                raise ValueError("Invalid request size")
            self.connection.settimeout(5)
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
                raise ValueError("Invalid request")
            action = payload.pop("action")
            result = (self.server.recording_review.dispatch(action, payload) if offline
                      else self.server.workbench.action(action, payload))
            self.json({"ok": True, **result})
        except (ValueError, TypeError, KeyError, OSError) as exc:
            message = str(exc)
            if offline and isinstance(exc, (KeyError, TypeError, OSError, json.JSONDecodeError)):
                message = f'请检查录像、标签及结果目录是否完整且可访问：{exc}'
            self.json({"ok": False, "error": message}, 400)
        except Exception:
            LOG.exception("Workbench action failed")
            self.json({"ok": False, "error": "操作失败，请查看日志 / Action failed; see log"}, 500)


def make_server(workbench, port=0):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.workbench = workbench
    server.recording_review = RecordingReview(ROOT / 'logs/object_grasp/recording_reviews')
    return server


def main():
    parser = argparse.ArgumentParser(description="物体抓取工作台：双视角采集、平面定位与实机抓取")
    parser.add_argument("--serve", action="store_true", help="仅启动本机网页服务，用于测试")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    folder = ROOT / "logs" / "object_grasp"
    folder.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=folder / ("app_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".log"),
                        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
    workbench = Workbench()
    server = make_server(workbench, args.port)
    url = f"http://127.0.0.1:{server.server_port}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        if args.serve:
            print(url, flush=True)
            while True:
                time.sleep(.5)
        else:
            import webview
            window = webview.create_window("物体抓取工作台 · 实机抓取", url, width=1380, height=880, min_size=(780, 600))

            def choose_recording_review_file(kind):
                if kind == 'prepare':
                    directory = folder / 'dual_sessions'
                    file_types = ('双路会话 JSON (*.json)',)
                elif kind == 'import':
                    directory = folder
                    file_types = ('标签 JSON (*.json)',)
                elif kind == 'predictions':
                    directory = folder
                    file_types = ('双路身份预测 JSON (*.json)',)
                elif kind == 'dynamic_pose':
                    directory = folder
                    file_types = ('动态坐标回放 JSON (*.json)',)
                elif kind == 'grasp_trial':
                    directory = workbench.trials.root
                    file_types = ('试验记录 JSON (*.json)',)
                else:
                    return None
                chosen = window.create_file_dialog(
                    webview.FileDialog.OPEN, directory=str(directory if directory.is_dir() else folder),
                    file_types=file_types)
                return chosen[0] if chosen else None

            def save_trial_export(ident, bundle=False):
                try:
                    snapshot = workbench.action('trial_record', {'id': ident})
                    prefix = 'TEST_ONLY_trial' if snapshot['trial'].get('test_only') is True else 'trial'
                    suffix = 'zip' if bundle else 'json'
                    chosen = window.create_file_dialog(
                        webview.FileDialog.SAVE, directory=str(folder),
                        save_filename=f'{prefix}_{snapshot["review"]["id"]}.{suffix}',
                        file_types=('试验与录像 ZIP (*.zip)' if bundle else '试验记录 JSON (*.json)',))
                    if not chosen:
                        return {'ok': True, 'cancelled': True}
                    export = export_trial_bundle if bundle else export_trial_record
                    path = export(snapshot, chosen[0], workbench.trials.root)
                    return {'ok': True, 'path': str(path)}
                except ValueError as exc:
                    return {'ok': False, 'error': str(exc)}
                except OSError as exc:
                    return {'ok': False, 'error': f'无法保存试验记录：{exc}'}

            def save_policy_comparison(scope):
                try:
                    report = workbench.action('trial_policy_comparison', {'scope': scope})
                    prefix = 'TEST_ONLY_' if scope == 'test_only' else ''
                    stamp = datetime.now().astimezone()
                    chosen = window.create_file_dialog(
                        webview.FileDialog.SAVE, directory=str(folder),
                        save_filename=f'{prefix}policy_comparison_{stamp:%Y%m%d_%H%M%S}.json',
                        file_types=('策略对照 JSON (*.json)',))
                    if not chosen:
                        return {'ok': True, 'cancelled': True}
                    document = dict(report, schema_version=1, exported_at=stamp.isoformat(),
                                    test_only=scope == 'test_only')
                    path = write_new_trial_json(document, chosen[0], workbench.trials.root)
                    return {'ok': True, 'path': str(path)}
                except (ValueError, OSError) as exc:
                    return {'ok': False, 'error': str(exc)}

            window.expose(choose_recording_review_file, save_trial_export, save_policy_comparison)
            window.events.closed += workbench.close
            webview.start()
    except KeyboardInterrupt:
        pass
    finally:
        workbench.close()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
