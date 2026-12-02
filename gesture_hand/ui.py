"""Web 界面层：本机 HTTP 服务 + pywebview 桌面窗口。

界面（gesture_hand/web/ 下的 HTML/CSS/JS）遵循工作区 beautyui 技能的
ThinkBook Toolkit 设计语言（web-recipes 配方）。本模块只做三件事：

1. Backend：把原 Tk 界面的业务方法（预览/连接/标定/调试/录制/配置）逐一
   转为 HTTP 动作；手动动作序列同样由唯一总线线程执行，沿用既有门禁；
2. 极简本机服务（仅绑定 127.0.0.1）：GET /api/state 轮询、GET /frame.jpg
   视频帧、POST /api/do 动作；
3. App：pywebview(Edge WebView2) 窗口承载页面；无窗口模式（冒烟/浏览器）也适用。

主题名保持「深色/浅色」：偏好文件与前端按名字匹配。
"""
from __future__ import annotations

from collections import deque
import copy
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np
from serial.tools import list_ports

from . import config as settings
from . import __version__
from .controller import Controller
from .mapping import Observation
from .thumb import MIN_ROOT_ARC_DEG, check_root_teaching, stable_root_direction
from .preferences import BUS_KINDS, SOURCES, THEME_NAMES, load_state, save_state
from .presets import PresetStore
from .vision import VisionWorker
from .video_import import MAX_VIDEO_BYTES, VIDEO_EXTENSIONS, receive_video

WEB_DIR = Path(__file__).resolve().parent / "web"
VIDEO_UPLOAD_DIR = settings.ROOT / "logs" / "video_inputs"
INTEGER_SETTINGS = ("camera", "width", "height", "speed")
POSE_BY_LABEL = {"不触发": None, "张开": "open", "弯曲": "closed", "食指伸展": "point", "剪刀手": "victory"}


def channel_field_value(key, text):
    """One mapping-form field to its config type; empty text means not calibrated."""
    if key == "enabled":
        return bool(text)
    if text in ("", None):
        return None
    return int(text) if key.endswith("delta") else float(text)


class QueueLog(logging.Handler):
    def __init__(self, sink):
        super().__init__()
        self.sink = sink

    def emit(self, record):
        try:
            self.sink(self.format(record))
        except Exception:
            pass


class Backend:
    """全部界面业务动作；Tk 版 App 的逻辑等价平移，动作入口统一走 do()。"""

    def __init__(self):
        self.ui_state = load_state()
        self.theme_name = self.ui_state["theme"]
        self.source_name = self.ui_state["source"]
        self.bus_kind = self.ui_state["bus_kind"]
        self.port_text = self.ui_state["port"]
        try:
            self.config_data = settings.load()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logging.exception("配置读取失败，临时使用预览默认值")
            self.config_data = settings.defaults()
            self.events = deque([f"配置读取失败：{exc}。本次先使用预览默认值，原文件未覆盖，请在映射页核对后保存。"], maxlen=200)
        else:
            self.events = deque(maxlen=200)
        if settings.ENVELOPE_ERROR:
            self.events.append("实机连接已禁用：" + settings.ENVELOPE_ERROR)
        self.config_data["endpoints_confirmed"] = False
        self.controller = Controller(self.config_data)
        self.confirmation_connection = None
        self.curve_points = {name: copy.deepcopy(self.config_data["channels"][name].get("curve_points", []))
                             for name in settings.CHANNELS}
        self.vision = None
        self.vision_generation = 0
        self.closed = False
        self.preview_running = False
        self._obs_lock = threading.Lock()
        self._latest_obs = None
        self._latest_fps = 0.
        self._latest_jpeg = None
        self.history = deque()
        self.ports = []
        self.log_lines = deque(maxlen=1500)
        self.log_seq = 0
        self._log_lock = threading.Lock()
        self.log_handler = QueueLog(self._on_log)
        self.log_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(self.log_handler)
        self.action_lock = threading.Lock()
        self.preset_store = PresetStore()
        if self.preset_store.load_error:
            self.events.append(self.preset_store.load_error)

    @property
    def preset_data(self):
        return self.preset_store.data

    # ---------- 日志 / 事件 ----------

    def _on_log(self, line):
        with self._log_lock:
            self.log_seq += 1
            self.log_lines.append((self.log_seq, line))

    def drain_events(self):
        """控制器事件与界面提示合并为页脚消息（对应 Tk 版 pump_queues）。"""
        for _ in range(100):
            try:
                self.events.append(self.controller.events.get_nowait())
            except Exception:
                break
        out = list(self.events)
        self.events.clear()
        return out

    # ---------- 预览 ----------

    @staticmethod
    def vision_fields(camera, width, height, hand_label):
        """Preview reads only the vision settings; mapping is validated on apply/arm."""
        return settings.vision_settings(camera, width, height, hand_label)

    def start_vision(self, camera, width, height, hand_label, video_path=None):
        if self.vision and self.vision.thread.is_alive():
            raise ValueError("视觉源正在运行或释放中，请先停止并稍候")
        cfg = {**self.vision_fields(camera, width, height, hand_label), "theme": self.theme_name}
        path = video_path
        source = {"摄像头": "camera", "视频回放": "video"}[self.source_name]
        if source == "video" and not path:
            raise ValueError("未选择视频文件")
        self.controller.pause("切换图像源：跟随已暂停")
        with self._obs_lock:
            self.history.clear()
            self._latest_obs, self._latest_fps, self._latest_jpeg = None, 0., None
        self.vision_generation += 1
        generation = self.vision_generation

        def receive(obs, image, fps):
            with self._obs_lock:
                if generation != self.vision_generation or self.closed:
                    return
                video_consumed = self.controller.offer(obs)
                self._latest_obs = obs
                self._latest_fps = fps
                # capture_human 信任最近1秒连续有效
                if obs.valid:
                    self.history.append(obs)
                    while self.history and self.history[0].captured < obs.captured - 1.0:
                        self.history.popleft()
                else:
                    self.history.clear()
                if image is not None:
                    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    if ok:
                        self._latest_jpeg = encoded.tobytes()
            if video_consumed is not None:
                video_consumed.wait()

        self.vision = VisionWorker(cfg, receive, source, path)
        self.vision.start()
        self.preview_running = True
        self._save_ui_state()
        logging.info("开始视觉源：%s", self.source_name)

    def stop_vision(self):
        # Report the source that was actually running, not the dropdown value.
        source, simulated = "unknown", False
        if self.vision:
            source = self.vision.source
            simulated = source == "video"
            self.vision.stop()
        with self._obs_lock:
            self.vision_generation += 1
            self.preview_running = False
            self.controller.offer(Observation(time.monotonic(), False, reason="已停止预览",
                                              simulated=simulated, source=source))
            self.controller.pause("视觉已停止，跟随暂停")
        self.events.append("视觉已停止；仅停止新目标，已下发指令可能仍在执行。")

    # ---------- 配置 ----------

    def gather(self, form):
        cfg = copy.deepcopy(self.config_data)
        for key, _lo, _hi, integer in settings.SETTING_RANGES:
            raw = form.get(key)
            cfg[key] = int(raw) if integer else float(raw)
        cfg["mode"] = "follow" if form.get("mode") == "follow" else "gesture"
        cfg["hand"] = settings.HAND_CHOICES[form.get("hand")]
        cfg["endpoints_confirmed"] = bool(form.get("endpoints_confirmed"))
        for name, fields in form.get("channels", {}).items():
            for key in ("enabled", "open_delta", "closed_delta", "human_open", "human_closed"):
                cfg["channels"][name][key] = channel_field_value(key, fields.get(key))
            points = fields.get("curve_points") or []
            cfg["channels"][name]["curve_points"] = copy.deepcopy(points)
            if name == "thumb_root" and fields.get("palm_directions") is not None:
                cfg["channels"][name]["palm_directions"] = copy.deepcopy(fields["palm_directions"])
            if cfg["channels"][name].get("palm_directions") is not None:
                cfg["channels"][name].update(human_open=None, human_closed=None)
        mapping = form.get("gesture_map") or {}
        if not isinstance(mapping, dict) or any(
                k not in settings.GESTURES or k == "None" or v not in settings.POSES for k, v in mapping.items()):
            raise ValueError("手势动作映射无效")
        cfg["gesture_map"] = {k: v for k, v in mapping.items() if k != "None"}
        return settings.validate(cfg)

    def invalidate_confirmation(self):
        self.confirmation_connection = None
        self.controller.invalidate_endpoints()
        if self.config_data.get("endpoints_confirmed"):
            self.config_data["endpoints_confirmed"] = False

    def confirm_endpoints(self, confirmed):
        if not confirmed:
            self.invalidate_confirmation()
            return
        snap = self.controller.snapshot()
        if not snap["connected"] or snap["simulated"] or snap["faulted"]:
            self.invalidate_confirmation()
            raise ValueError("请先连接实机并读基准，处理故障后再确认当前端点")
        self.confirmation_connection = snap["connection_id"]
        self.confirmation_revision = snap["confirmation_revision"]
        self.confirmed_config = copy.deepcopy(self.config_data)

    def apply_config(self, form, review=None):
        self.controller.pause("修改配置：跟随已暂停")
        cfg = self.gather(form)
        connection = revision = None
        if cfg["endpoints_confirmed"]:
            snap = self.controller.snapshot()
            if review is None:
                connection = self.confirmation_connection
                revision = getattr(self, "confirmation_revision", None)
                previous = getattr(self, "confirmed_config", {})
                if any(cfg[k] != previous.get(k) for k in cfg if k != "endpoints_confirmed"):
                    raise ValueError("映射已修改，请重新核对当前配置")
            else:
                connection, revision = review["connection_id"], review["confirmation_revision"]
            if (not snap["connected"] or snap["faulted"] or snap["simulated"]
                    or connection != snap["connection_id"] or revision != snap["confirmation_revision"]):
                raise ValueError("连接、基准或配置已变化，请重新核对")
        settings.save(cfg)
        self.config_data = cfg
        self.curve_points = {name: copy.deepcopy(cfg["channels"][name].get("curve_points", []))
                             for name in settings.CHANNELS}
        self.controller.request("configure", cfg, confirmation_connection=connection,
                                confirmation_revision=revision)
        self.confirmation_connection = None
        self.events.append("配置已保存并应用；跟随已暂停，重新启用后使用新映射。视觉源参数在重开预览后生效。")

    def reload_config(self):
        self.config_data = settings.load()
        self.curve_points = {name: copy.deepcopy(self.config_data["channels"][name].get("curve_points", []))
                             for name in settings.CHANNELS}
        self.controller.request("configure", self.config_data)
        return self.config_data

    def capture_human(self, key, channel=None, peer=None):
        self.controller.pause("人手标定：跟随已暂停")
        if key not in ("human_open", "human_closed"):
            raise ValueError("请选择要采集的 A 或 B 姿态")
        if channel is not None and channel not in settings.CHANNELS:
            raise ValueError("请选择有效的标定通道")
        if not self.preview_running:
            raise ValueError("请开启真实相机后再标定")
        now = time.monotonic()
        with self._obs_lock:
            recent = []
            max_gap = .3  # same freshness requirement between frames and at capture time
            for obs in reversed(self.history):
                if not (obs.valid and not obs.simulated and obs.source != "video" and 0 <= now - obs.captured <= 1.0):
                    break
                if recent and (obs.hand != recent[-1].hand or not 0 < recent[-1].captured - obs.captured <= max_gap):
                    break
                recent.append(obs)
            recent.reverse()
        if len(recent) < 5 or recent[-1].captured - recent[0].captured < .75:
            raise ValueError("请开启真实相机，让所选手保持稳定约1秒；录像不能标定实机输入")
        latest = recent[-1]
        if now - latest.captured > max_gap:
            raise ValueError("手部刚丢失或切换，请重新保持姿态")
        values = {}
        if channel == "thumb_root":
            direction = stable_root_direction(recent)
            other = "human_closed" if key == "human_open" else "human_open"
            check_root_teaching({key: direction, **({other: peer} if peer is not None else {})})
            values[channel] = direction
        elif channel:
            values[channel] = self._stable_bend(recent, channel)
            if channel in ("thumb_mid", "thumb_tip") and peer is not None:
                if (type(peer) not in (int, float) or not 0 <= peer <= 1
                        or abs(values[channel] - peer) < .05):
                    raise ValueError(f"{settings.LABELS[channel]}的 A、B 弯曲差不足，请单独弯曲本节后重采")
        else:
            values = {name: self._stable_bend(recent, name) for name in ("index", "middle", "ring")}
        self.invalidate_confirmation()
        self.events.append("人手端点已采集，需应用并保存。实机舵机端点仍需单独核对。")
        return values

    @staticmethod
    def _stable_bend(recent, name):
        samples = [o.features[name] for o in recent]
        low, high = np.percentile(samples, [10, 90])
        if not np.isfinite([low, high]).all() or high - low >= .05:
            raise ValueError(f"{settings.LABELS[name]}在采集窗口内仍在移动，请保持姿态后重采")
        return float(np.median(samples))

    # ---------- 连接 / 跟随 ----------

    def connect(self, simulated, port):
        if simulated is not False:
            raise ValueError("仅支持真实 HLS 串口")
        if not port:
            raise ValueError("请选择或填写实际串口号")
        self.invalidate_confirmation()
        self.controller.request("connect", (simulated, port))
        # 记住实际用到的总线组合；下次启动直接预填。
        self.bus_kind = "HLS实机"
        self.port_text = str(port).strip()
        self._save_ui_state()

    def arm(self, review=None):
        cfg = self.controller.config.copy()
        if review is not None:
            snap = self.controller.snapshot()
            if (review.get("connection_id") != snap["connection_id"]
                    or review.get("confirmation_revision") != snap["confirmation_revision"]):
                raise ValueError("连接、基准或配置已变化，请重新核对")
            if review.get("confirmed") is True:
                cfg["endpoints_confirmed"] = True
        settings.validate(cfg, for_live=True)
        self.controller.request("arm", review, motion_guard=review if review and "motion_epoch" in review else None)

    def rebase(self):
        self.invalidate_confirmation()
        self.controller.request("rebase")

    def reset_all(self, speed, motion_guard=None):
        snap = self.controller.snapshot()
        if not snap["connected"] or snap["faulted"]:
            raise ValueError("请先连接总线并处理故障")
        try:
            speed = int(speed)
        except (TypeError, ValueError):
            raise ValueError("速度必须是 1–60 的整数") from None
        if not 1 <= speed <= 60:
            raise ValueError("速度必须在 1–60")
        self.controller.request("reset_all", speed, motion_guard=motion_guard)
        self.confirmation_connection = None

    def sample_position(self, channel):
        if channel not in settings.CHANNELS:
            raise ValueError("无效通道")
        snap = self.controller.snapshot()
        if not snap["connected"] or snap["faulted"] or snap["simulated"]:
            raise ValueError("请连接真实 HLS 控制器并处理故障后采集端点")
        done, result = threading.Event(), {}
        self.controller.request("sample_position", (channel, snap["connection_id"], done, result))
        if not done.wait(5):
            raise ValueError("位置读取超时，请稍后重试；没有填入端点")
        if "error" in result:
            raise ValueError(result["error"])
        latest = self.controller.snapshot()
        if (latest["connection_id"] != result["connection_id"] or not latest["connected"]
                or latest["faulted"] or latest["bases"].get(channel) != result["base"]):
            raise ValueError("读取期间连接或基准发生变化，请重新采集")
        self.invalidate_confirmation()
        return result

    def refresh_ports(self):
        self.ports = [item.device for item in list_ports.comports()]
        self.events.append("可用串口：" + (", ".join(self.ports) or "未发现串口"))

    # ---------- 基准 ----------

    def set_base(self, channel, value):
        if channel not in settings.CHANNELS:
            raise ValueError("通道选择无效")
        try:
            steps = int(value)
        except (TypeError, ValueError):
            raise ValueError("新基准步数必须是整数") from None
        self.controller.request("set_base", (channel, steps))

    def base_here(self, channel):
        self.controller.request("base_here", channel)

    def restore_base(self, channel):
        self.controller.request("restore_base", channel)

    def save_snapshot(self, kind):
        if kind not in ("auto", "manual"):
            raise ValueError("快照类型无效")
        self.controller.request("save_base_snapshot", kind)

    def restore_snapshot(self, kind, snapshot_id):
        if not self.controller.snapshot()["connected"]:
            raise ValueError("请先连接总线")
        if kind not in ("auto", "manual"):
            raise ValueError("快照类型无效")
        self.invalidate_confirmation()
        self.controller.request("restore_base_snapshot", (kind, snapshot_id))

    def delete_snapshot(self, kind, snapshot_id):
        if kind not in ("auto", "manual"):
            raise ValueError("快照类型无效")
        self.controller.request("delete_base_snapshot", (kind, snapshot_id))

    def debug_move(self, channel, mode, value, speed, motion_guard=None):
        if channel not in settings.CHANNELS:
            raise ValueError("通道选择无效")
        snap = self.controller.snapshot()
        if not snap["connected"]:
            raise ValueError("请先连接总线")
        try:
            target = int(value)
        except (TypeError, ValueError):
            raise ValueError("目标值必须是整数步数") from None
        if mode == "offset":
            target += snap["bases"].get(channel, 0)
        if not -20000 <= target <= 20000:
            raise ValueError("目标超出 ±20000")
        try:
            speed_value = int(speed)
        except (TypeError, ValueError):
            raise ValueError("速度必须是 1–60 的整数") from None
        if not 1 <= speed_value <= 60:
            raise ValueError("速度必须在 1–60（实机验证上限）")
        self.controller.request("debug_move", ({channel: target}, speed_value), motion_guard=motion_guard)
        self.confirmation_connection = None

    def debug_reset(self, channel, motion_guard=None):
        """复位（回基准）：单路受信复位，不受单步包络限制。"""
        if channel not in settings.CHANNELS:
            raise ValueError("通道选择无效")
        snap = self.controller.snapshot()
        if not snap["connected"]:
            raise ValueError("请先连接总线")
        self.controller.request("debug_reset", channel, motion_guard=motion_guard)
        self.confirmation_connection = None

    # ---------- 曲线 ----------

    def _curve_channel(self, channel):
        if channel not in settings.CHANNELS:
            raise ValueError("通道选择无效")
        return channel

    def curve_add(self, channel, ratio, delta, open_delta, closed_delta):
        name = self._curve_channel(channel)
        try:
            ratio_value = float(ratio) / 100.
            delta_value = int(delta)
            start, end = int(open_delta), int(closed_delta)
        except (TypeError, ValueError):
            raise ValueError("比例/步数/端点必须是数字") from None
        points = [copy.deepcopy(p) for p in self.curve_points[name] if abs(p["ratio"] - ratio_value) >= 1e-6]
        points.append({"ratio": ratio_value, "delta": delta_value})
        points.sort(key=lambda p: p["ratio"])
        settings.validate_curve_points(name, start, end, points)
        self.controller.pause("编辑多点映射：跟随已暂停")
        self.curve_points[name] = points
        self.invalidate_confirmation()
        self.events.append("中间点已更新，尚未保存；核对当前锚点和工作点后再确认并应用。")
        return dict(self.curve_points)

    def curve_remove(self, channel, index):
        name = self._curve_channel(channel)
        points = self.curve_points[name]
        if not 0 <= int(index) < len(points):
            raise ValueError("请选择一个中间点；0%与100%端点请在上表修改")
        self.controller.pause("编辑多点映射：跟随已暂停")
        points.pop(int(index))
        self.invalidate_confirmation()
        return dict(self.curve_points)

    def curve_reset(self, channel):
        name = self._curve_channel(channel)
        self.controller.pause("恢复线性映射：跟随已暂停")
        self.curve_points[name] = []
        self.invalidate_confirmation()
        return dict(self.curve_points)

    # ---------- 预设 / 杂项 ----------

    def import_preset(self, name):
        if name not in self.preset_data:
            raise ValueError("动作不存在")
        self.controller.pause("导入端点：跟随已暂停")
        final = {}
        for step in self.preset_data.get(name, []):
            final.update({k: v for k, v in step.get("deltas", {}).items() if k in settings.CHANNELS})
        self.invalidate_confirmation()
        self.events.append("旧预设末姿态已填入，尚未保存或启用；请实测核对当前锚点。")
        return final

    def save_preset(self, args):
        self.controller.pause("编辑动作：跟随已暂停")
        name = self.preset_store.save(args["name"], args["steps"],
            original=args.get("original"), revision=args.get("revision"))
        self.events.append(f"动作已保存：{name}；没有自动运行")
        return {"name": name, "presets": self.preset_data, "revision": self.preset_store.revision}

    def delete_preset(self, args):
        if args.get("confirmed") is not True:
            raise ValueError("请确认要删除的动作")
        self.controller.pause("删除动作：跟随已暂停")
        self.preset_store.delete(args["name"], revision=args.get("revision"))
        self.events.append(f"动作已删除：{args['name']}；配置备份已保留")
        return {"presets": self.preset_data, "revision": self.preset_store.revision}

    def run_preset(self, args):
        self.preset_store.check_revision(args.get("revision"))
        name = args["name"]
        if name not in self.preset_data:
            raise ValueError("动作不存在")
        snap = self.controller.snapshot()
        if not snap["connected"] or snap["faulted"]:
            raise ValueError("请先连接总线并处理故障")
        if (args.get("confirmed") is not True or args.get("connection_id") != snap["connection_id"]
                or args.get("bases") != snap["bases"]):
            raise ValueError("请在当前连接和基准下核对全部动作步骤，再确认运行")
        raw_speed = args["speed"]
        if isinstance(raw_speed, bool) or str(raw_speed).strip() not in {str(n) for n in range(1, 61)}:
            raise ValueError("动作速度须为 1–60 的整数")
        self.controller.request("run_preset", dict(name=name, steps=self.preset_data[name],
            speed=int(raw_speed), connection_id=snap["connection_id"], bases=snap["bases"]))

    def set_theme(self, theme):
        if theme not in THEME_NAMES:
            raise ValueError("界面主题无效")
        self.theme_name = theme
        self._save_ui_state()
        logging.info("界面主题：%s", self.theme_name)

    def set_source(self, source):
        if source not in SOURCES:
            raise ValueError("画面来源无效")
        self.source_name = source
        self._save_ui_state()

    def set_bus(self, bus_kind, port):
        """记住工作台的总线类型与串口号输入（只记偏好，不发起连接）。"""
        if bus_kind not in BUS_KINDS:
            raise ValueError("总线类型无效")
        port = str(port or "").strip()
        if len(port) > 32:
            raise ValueError("串口号过长")
        self.bus_kind = bus_kind
        self.port_text = port
        self._save_ui_state()

    def _save_ui_state(self):
        save_state({"source": self.source_name, "theme": self.theme_name,
                    "bus_kind": self.bus_kind, "port": self.port_text})

    def open_manual(self):
        os.startfile(settings.ROOT / "docs" / "使用手册.md")

    # ---------- 状态 ----------

    def preview_state(self):
        with self._obs_lock:
            obs, fps, jpeg = self._latest_obs, self._latest_fps, self._latest_jpeg
        running = self.preview_running and self.vision is not None and self.vision.thread.is_alive()
        if not running:
            if obs is not None and obs.source == "video" and obs.reason:
                return {"running": False, "fps": 0., "gesture_label": "录像识别已结束",
                        "score_text": obs.reason, "signal_text": "可重新开始识别，或选择其他视频。"}
            return {"running": False, "fps": 0., "gesture_label": "等待画面",
                    "score_text": "", "signal_text": ""}
        if obs is not None and obs.valid:
            gesture = settings.GESTURES.get(obs.gesture, obs.gesture)
            source_label = "录像识别" if obs.source == "video" else "实时"
            score = f"{source_label} · {obs.hand} · 手势分数 {obs.score:.0%}"
        elif obs is not None:
            gesture, score = "未检测到手", obs.reason
        else:
            gesture, score = "等待画面", ""
        signal = ("录像识别仅用于检查，不用于实机跟随" if obs is not None and obs.source == "video"
                  else "回放输入禁止驱动实机" if obs is not None and obs.simulated
                  else "真实相机输入 · 还需单独启用跟随才发送动作")
        direction, bends = None, {}
        if obs and obs.valid and (obs.features or obs.thumb_direction is not None):
            if 0 <= time.monotonic() - obs.captured <= self.config_data["stale_seconds"]:
                direction = obs.thumb_direction
                bends = {name: obs.features[name] for name in ("thumb_mid", "thumb_tip") if name in obs.features}
        return {"running": True, "fps": fps, "gesture_label": gesture,
                "score_text": score, "signal_text": signal, "thumb_direction": direction, "thumb_bends": bends}

    def latest_jpeg(self):
        with self._obs_lock:
            return self._latest_jpeg

    def meta(self):
        return {
            "channels": [{"name": name, "label": settings.LABELS[name],
                          "servo_id": settings.SERVO_IDS[name], "limit": settings.LIMITS[name]}
                         for name in settings.CHANNELS],
            "gestures": settings.GESTURES,
            "thumb_min_arc_deg": MIN_ROOT_ARC_DEG,
            "sources": list(SOURCES),
            "themes": list(THEME_NAMES),
            "video_upload_max_bytes": MAX_VIDEO_BYTES,
            "video_extensions": list(VIDEO_EXTENSIONS),
        }

    def state(self, since_seq):
        snap = self.controller.snapshot()
        # 端点确认与当前绑定连接同生共死（Tk 版 refresh_connection 的守卫）
        if (self.confirmation_connection is not None
                and (not snap["connected"] or snap["connection_id"] != self.confirmation_connection
                     or snap["faulted"])):
            self.invalidate_confirmation()
        with self._log_lock:
            logs = [line for seq, line in self.log_lines if seq > since_seq]
        return {
            "version": __version__,
            "seq": self.log_seq,
            "meta": self.meta(),
            "theme": self.theme_name,
            "source": self.source_name,
            "bus_kind": self.bus_kind,
            "port": self.port_text,
            "config": {**self.config_data, "endpoints_confirmed": snap["endpoints_confirmed"]},
            "curve_points": {name: list(points) for name, points in self.curve_points.items()},
            "controller": snap,
            "preview": self.preview_state(),
            "ports": self.ports,
            "presets": self.preset_data,
            "presets_revision": self.preset_store.revision,
            "presets_error": self.preset_store.load_error,
            "logs": logs,
            "events": self.drain_events(),
        }

    # ---------- 动作分发 ----------

    # 急停/暂停/断开只改控制器的线程安全状态（epoch、暂停标记、事件队列），
    # 不抢 action_lock：慢动作持锁期间（sample_position 最多等 5 秒）也必须立即生效。
    UNLOCKED_ACTIONS = frozenset({"emergency_stop", "pause", "disconnect"})

    def do(self, action, args):
        if action in self.UNLOCKED_ACTIONS:
            return self._do(action, args)
        if action in ("debug_move", "debug_reset", "reset_all") and "motion_guard" not in args:
            snap = self.controller.snapshot()
            args = {**args, "motion_guard": {k: snap[k] for k in ("connection_id", "motion_epoch")}}
        with self.action_lock:
            return self._do(action, args)

    def _do(self, action, args):
        """所有界面动作的统一入口；任何异常都暂停跟随并回传（对应 Tk 版 callback_error）。"""
        try:
            result = {"ok": True}
            if action == "set_source":
                self.set_source(args["source"])
            elif action == "set_theme":
                self.set_theme(args["theme"])
            elif action == "set_bus":
                self.set_bus(args["bus_kind"], args.get("port", ""))
            elif action == "choose_video":
                return self.choose_video()
            elif action == "start_preview":
                self.start_vision(args["camera"], args["width"], args["height"],
                                  args["hand"], args.get("video_path"))
            elif action == "stop_preview":
                self.stop_vision()
            elif action == "record":
                self.controller.request("record")
            elif action == "read_positions":
                self.controller.request("read")
            elif action == "disconnect":
                self.controller.request("disconnect")
            elif action == "pause":
                self.controller.request("pause")
            elif action == "emergency_stop":
                self.controller.emergency_stop()
            elif action == "refresh_ports":
                self.refresh_ports()
            elif action == "connect":
                self.connect(args.get("simulated", False), args.get("port", ""))
            elif action == "arm":
                self.arm(args.get("review"))
            elif action == "rebase":
                self.rebase()
            elif action == "reset_all":
                self.reset_all(args["speed"], args.get("motion_guard"))
            elif action == "sample_position":
                result.update(self.sample_position(args["channel"]))
            elif action == "apply_config":
                self.apply_config(args["config"], args.get("review"))
                result["config"] = self.config_data
            elif action == "invalidate_endpoints":
                self.invalidate_confirmation()
            elif action == "reload_config":
                result["config"] = self.reload_config()
            elif action == "confirm_endpoints":
                self.confirm_endpoints(bool(args["confirmed"]))
            elif action == "capture":
                result["values"] = self.capture_human(args["key"], args.get("channel"), args.get("peer"))
            elif action == "set_base":
                self.set_base(args["channel"], args["value"])
            elif action == "base_here":
                self.base_here(args["channel"])
            elif action == "restore_base":
                self.restore_base(args["channel"])
            elif action == "save_snapshot":
                self.save_snapshot(args["kind"])
            elif action == "restore_snapshot":
                self.restore_snapshot(args["kind"], args.get("snapshot_id"))
            elif action == "delete_snapshot":
                self.delete_snapshot(args["kind"], args.get("snapshot_id"))
            elif action == "debug_move":
                self.debug_move(args["channel"], args.get("mode", "offset"),
                                args["value"], args["speed"], args.get("motion_guard"))
            elif action == "debug_reset":
                self.debug_reset(args["channel"], args.get("motion_guard"))
            elif action == "curve_add":
                result["curve_points"] = self.curve_add(
                    args["channel"], args["ratio"], args["delta"],
                    args["open_delta"], args["closed_delta"])
            elif action == "curve_remove":
                result["curve_points"] = self.curve_remove(args["channel"], args["index"])
            elif action == "curve_reset":
                result["curve_points"] = self.curve_reset(args["channel"])
            elif action == "import_preset":
                result["deltas"] = self.import_preset(args["name"])
            elif action == "save_preset":
                result.update(self.save_preset(args))
            elif action == "delete_preset":
                result.update(self.delete_preset(args))
            elif action == "run_preset":
                self.run_preset(args)
            elif action == "open_manual":
                self.open_manual()
            else:
                raise ValueError(f"未知动作：{action}")
            return result
        except Exception as exc:
            logging.exception("界面操作失败：%s", action)
            self.controller.pause("界面操作失败：跟随已暂停")
            return {"ok": False, "error": str(exc)}

    def choose_video(self):
        import webview
        if not webview.windows:
            return {"ok": False, "error": "选择视频文件需要桌面窗口；浏览器模式暂不支持视频回放"}
        path = webview.windows[0].create_file_dialog(
            webview.FILE_DIALOG_OPEN, allow_multiple=False,
            file_types=("视频 (*.mp4;*.avi;*.mov;*.mkv)", "所有文件 (*.*)"),
        )
        if not path:
            return {"ok": False, "error": "未选择视频文件"}
        return {"ok": True, "path": path[0] if isinstance(path, (list, tuple)) else path}

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.stop_vision()
        except Exception:
            logging.exception("停止视觉线程失败")
        self.controller.close()
        if self.controller.thread.is_alive():
            self.controller.thread.join()
        logging.getLogger().removeHandler(self.log_handler)


class Handler(BaseHTTPRequestHandler):
    backend: Backend = None

    def log_message(self, format, *args):  # noqa: A002 - BaseHTTPRequestHandler 签名
        pass

    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _reject_foreign_host(self):
        # DNS rebinding 可把恶意域名解析到 127.0.0.1，绕开浏览器对 JSON 请求的
        # 跨源预检；只接受本机 Host 头，与 /api/video 的 Origin 校验互补。
        host = self.headers.get("Host", "")
        if host in (f"127.0.0.1:{self.server.server_port}",
                    f"localhost:{self.server.server_port}"):
            return False
        self._json({"ok": False, "error": "请通过 http://127.0.0.1:本机端口 访问本服务"}, 403)
        return True

    def do_GET(self):
        if self._reject_foreign_host():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = (WEB_DIR / "index.html").read_bytes()
            self._send(200, body, "text/html; charset=utf-8")
        elif parsed.path == "/app.css":
            self._send(200, (WEB_DIR / "app.css").read_bytes(), "text/css; charset=utf-8")
        elif parsed.path == "/app.js":
            self._send(200, (WEB_DIR / "app.js").read_bytes(), "text/javascript; charset=utf-8")
        elif parsed.path == "/app.ico":
            self._send(200, (WEB_DIR / "app.ico").read_bytes(), "image/x-icon")
        elif parsed.path == "/api/state":
            try:
                seq = int(parse_qs(parsed.query).get("seq", ["0"])[0])
            except ValueError:
                seq = 0
            self._json(self.backend.state(seq))
        elif parsed.path == "/frame.jpg":
            jpeg = self.backend.latest_jpeg()
            if jpeg:
                self._send(200, jpeg, "image/jpeg")
            else:
                self.send_response(404)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self._reject_foreign_host():
            return
        if urlparse(self.path).path == "/api/video":
            previous_timeout = self.connection.gettimeout()
            try:
                origin = self.headers.get("Origin")
                if origin and origin != f"http://127.0.0.1:{self.server.server_port}":
                    raise ValueError("请在本软件页面中选择视频")
                if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/octet-stream":
                    raise ValueError("视频请求格式无效")
                length = int(self.headers.get("Content-Length", 0))
                filename = parse_qs(urlparse(self.path).query).get("name", [""])[0]
                self.connection.settimeout(30)
                path = receive_video(self.rfile, length, filename, VIDEO_UPLOAD_DIR)
                self._json({"ok": True, "path": str(path), "name": Path(filename).name})
            except (OSError, ValueError) as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
            finally:
                self.connection.settimeout(previous_timeout)
            return
        if urlparse(self.path).path != "/api/do":
            self.send_response(404)
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._json({"ok": False, "error": "请求格式无效"}, 400)
            return
        if length > 10 * 1024 * 1024:
            self._json({"ok": False, "error": "请求体过大"}, 413)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            action = payload.pop("action")
        except (ValueError, KeyError):
            self._json({"ok": False, "error": "请求格式无效"}, 400)
            return
        self._json(self.backend.do(action, payload))


def make_server(backend):
    handler = type("BoundHandler", (Handler,), {"backend": backend})
    # 默认临时端口；设 GESTURE_WEB_PORT 可固定端口（浏览器调试/演示用）
    port = int(os.environ.get("GESTURE_WEB_PORT", "0") or 0)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    return server


class App:
    """pywebview 桌面窗口（WebView2）；冒烟/浏览器调试直接访问 self.url。"""

    def __init__(self):
        self.backend = Backend()
        self.server = make_server(self.backend)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.window = None
        self.smoke_failed = False


    def run(self):
        import webview
        self.window = webview.create_window(
            f"手势 · 软体手映射控制台 v{__version__}", self.url,
            width=1380, height=880, min_size=(1100, 800))
        self.window.events.closed += lambda: self.close()
        webview.start(self._apply_window_icon)

    def _apply_window_icon(self):
        """窗口创建后把标题栏/任务栏的 Python 默认图标换成机器手 app.ico。

        pywebview 在 Windows 下的窗口是 WinForms Form；图标只能等 GUI 启动后
        通过底层对象设置，失败只降级为默认图标，不影响功能。
        """
        icon_path = WEB_DIR / "app.ico"
        try:
            native = None
            for _ in range(50):
                native = getattr(self.window, "native", None)
                if native is not None:
                    break
                time.sleep(0.1)
            if native is None:
                raise RuntimeError("窗口底层对象不可用")
            import clr
            clr.AddReference("System.Drawing")
            from System.Drawing import Icon
            native.Icon = Icon(str(icon_path))
            logging.info("窗口图标已设置（gesture_hand/web/app.ico）")
        except Exception:
            logging.warning("未能设置窗口图标，使用默认图标", exc_info=True)

    def close(self):
        self.backend.close()
        self.server.shutdown()
        self.server.server_close()
