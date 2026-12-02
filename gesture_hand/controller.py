from __future__ import annotations

import copy
import csv
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import queue
import threading
import time

from .config import CHANNELS, LABELS, POSITION_LIMIT, ROOT, validate
from .mapping import Planner, SlewLimiter, servo_targets
from .presets import validate_sequence
from .robot import (Project10Hand, _remove_base_snapshot,
                    _restore_base_snapshot, _save_base_snapshot)

LOG = logging.getLogger(__name__)
FEEDBACK_INTERVAL = .5

# 这些命令一经请求就暂停跟随，避免排队期间继续按旧状态发出目标。
PAUSING_COMMANDS = frozenset({"pause", "disconnect", "configure", "rebase",
                              "set_base", "base_here", "restore_base", "debug_move",
                              "debug_read", "debug_reset", "reset_all", "sample_position",
                              "restore_base_snapshot", "delete_base_snapshot", "run_preset"})


@dataclass(frozen=True, kw_only=True)
class QueuedCommand:
    name: str
    payload: object
    connection_id: int | None = None
    operation_epoch: int | None = None


class SessionRecorder:
    def __init__(self):
        self.file = self.writer = None

    def start(self, config, meta, user_config):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        folder = ROOT / "logs" / f"session_{stamp}"
        folder.mkdir(parents=True)
        (folder / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        (folder / "user_config.json").write_text(json.dumps(user_config, ensure_ascii=False, indent=2), encoding="utf-8")
        # 配置快照保存本次使用的映射，元数据另记总线类型，回看时才能区分模拟数据和实机标定。
        (folder / "recording_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        self.file = (folder / "observations.csv").open("x", newline="", encoding="utf-8-sig")
        columns = ["timestamp", "valid", "simulated", "input_source", "hand", "gesture", "score", "state",
                   "capture_monotonic", "last_send_monotonic", "feedback_monotonic"]
        columns.extend(f"{kind}_{n}" for kind in ("bend", "target", "sent", "feedback") for n in CHANNELS)
        columns.extend(f"thumb_dir_{axis}" for axis in "xyz")
        columns.append("media_seconds")
        self.writer = csv.DictWriter(self.file, fieldnames=columns)
        self.writer.writeheader()
        return folder

    def write(self, obs, targets, state, *, sent=None, sent_at=None, feedback=None, feedback_at=None):
        if self.writer is None:
            return
        row = dict(timestamp=f"{time.time():.6f}", valid=obs.valid, simulated=obs.simulated, input_source=obs.source,
                   hand=obs.hand, gesture=obs.gesture, score=obs.score, state=state)
        row.update({f"bend_{n}": obs.features.get(n, "") for n in CHANNELS})
        if obs.thumb_direction is not None:
            row.update(zip(("thumb_dir_x", "thumb_dir_y", "thumb_dir_z"), obs.thumb_direction))
        row.update({f"target_{n}": targets.get(n, "") for n in CHANNELS})
        row.update(capture_monotonic=obs.captured, media_seconds=obs.media_seconds,
                   last_send_monotonic=sent_at, feedback_monotonic=feedback_at)
        if sent is not None:
            row.update({f"sent_{n}": v for n, v in sent.items()})
        if feedback is not None:
            row.update({f"feedback_{n}": v for n, v in feedback.items()})
        self.writer.writerow(row)
        self.file.flush()

    def close(self):
        if self.file is not None:
            self.file.close()
        self.file = self.writer = None


class Controller:
    """由一个控制线程操作总线，手势跟随只取最新观测，避免积压过时的运动目标。"""
    def __init__(self, config):
        self.config = validate(config)
        self.config["endpoints_confirmed"] = False
        self.connection_id = 0
        self.confirmation_revision = 0
        self.input_revision = 0
        self.lock = threading.RLock()
        self.events = queue.Queue()
        self.actions: queue.Queue[QueuedCommand] = queue.Queue()
        self.observation = None
        self.video_consumed = None
        self.backend = None
        self.planner = Planner(self.config)
        self.limiter = None
        self.connected = self.armed = self.faulted = False
        self.armed_hand = ""
        self.values, self.targets, self.feedback = {}, {}, {}
        self.stable_gesture = ""
        self.status = "仅预览 · 未连接总线"
        self.last_sent = {}
        self.planned_observation = None
        self.last_send_time = 0.
        self.last_feedback_time = 0.
        self.last_packet_at = None
        self.epoch = 0
        self.motion_revision = 0
        self.sequence = None
        self.sequence_state = {"running": False, "status": "尚未运行动作"}
        self.stop_event = threading.Event()
        self.estop_event = threading.Event()
        self.recorder = SessionRecorder()
        self.thread = threading.Thread(target=self.run, daemon=True, name="soft-hand-bus")
        self.thread.start()

    def emit(self, text):
        LOG.info(text)
        self.events.put(text)

    def offer(self, observation):
        with self.lock:
            previous = self.observation
            if self.video_consumed is not None:
                self.video_consumed.set()
            # 视频解码可能快于映射，回放须等当前帧处理完再读下一帧。实时相机则持续提供最新画面。
            self.video_consumed = (threading.Event() if observation.source == "video"
                                   and not self.stop_event.is_set() else None)
            self.observation = observation
            changed = previous is not None and (
                observation.hand != previous.hand
                or observation.captured - previous.captured > self.config["stale_seconds"])
            if changed or not self.live_input(observation, time.monotonic()):
                self.input_revision += 1
                if self.armed:
                    self.pause("跟随已暂停：拇指根部方向丢失，请重新启用" if self.missing_thumb_direction(observation)
                               else "跟随已暂停：手丢失、切换或画面过期，请重新启用")
                    self.emit(self.status)
            return self.video_consumed

    def missing_thumb_direction(self, obs):
        root = self.config["channels"]["thumb_root"]
        return (self.config["mode"] == "follow" and root["enabled"] and root.get("palm_directions") is not None
                and obs is not None and obs.valid and obs.thumb_direction is None)

    def live_input(self, obs, now):
        return (obs is not None and obs.valid and not obs.simulated and obs.source != "video"
                and obs.hand in ("Left", "Right") and self.config["hand"] in ("Any", obs.hand)
                and now - obs.captured <= self.config["stale_seconds"] and not self.missing_thumb_direction(obs))

    def invalidate_endpoints(self, *, cancel_debug=True):
        with self.lock:
            self.confirmation_revision += 1
            self.config["endpoints_confirmed"] = False
            self.pause("端点确认已清除，请按当前基准重新核对", cancel_debug=cancel_debug)

    def snapshot(self):
        with self.lock:
            return dict(connected=self.connected, armed=self.armed, faulted=self.faulted, status=self.status,
                        connection_id=self.connection_id,
                        motion_epoch=self.motion_revision,
                        confirmation_revision=self.confirmation_revision,
                        endpoints_confirmed=self.config["endpoints_confirmed"],
                        active_endpoints={n: [c["open_delta"], c["closed_delta"]]
                                          for n, c in self.config["channels"].items() if c["enabled"]},
                        values=self.values.copy(), targets=self.targets.copy(), feedback=self.feedback.copy(), sent=self.last_sent.copy(),
                        gesture=self.stable_gesture, recording=self.recorder.file is not None,
                        simulated=self.backend is not None and self.backend.simulated,
                        sequence=dict(self.sequence_state),
                        bases=self.backend.base.copy() if self.backend else {},
                        startup_bases=getattr(self.backend, "startup_base", {}).copy() if self.backend else {},
                        base_history={k: [dict(id=s["id"], time=s["time"], source=s["source"],
                                               positions=dict(s["positions"]))
                                          for s in v] for k, v in
                                      getattr(self.backend, "base_history", {"auto": [], "manual": []}).items()})

    def request(self, command, payload=None, *, confirmation_connection=None, confirmation_revision=None,
                motion_guard=None):
        with self.lock:
            if motion_guard is not None and (motion_guard.get("connection_id") != self.connection_id
                                             or motion_guard.get("motion_epoch") != self.motion_revision):
                raise ValueError("控制请求已取消：连接或控制状态已变化")
            if command in ("debug_move", "debug_reset", "reset_all"):
                # 连续拖动滑块时保留本次拖动的操作凭据，较新的目标会使仍在排队的旧目标失效。
                self.invalidate_endpoints(cancel_debug=command != "debug_move")
            elif command in PAUSING_COMMANDS:
                self.pause("已暂停发送新目标")
            if command == "arm":
                payload = (self.epoch, self.input_revision, copy.deepcopy(payload))
            elif command == "reset_all":
                payload = (payload, self.epoch)
            elif command == "run_preset":
                payload = (copy.deepcopy(payload), self.epoch)
            elif command == "configure":
                revision = self.confirmation_revision if confirmation_revision is None else confirmation_revision
                payload = (copy.deepcopy(payload), confirmation_connection, revision)
            if command == "save_base_snapshot":
                # 快照属于请求时的连接，暂停跟随后仍可保存。调试运动还须在同一轮操作内执行。
                if not self.connected:
                    raise ValueError("请先连接总线再保存基准快照")
                item = QueuedCommand(name=command, payload=payload, connection_id=self.connection_id)
            elif command in ("debug_move", "debug_reset"):
                item = QueuedCommand(name=command, payload=payload, connection_id=self.connection_id,
                                     operation_epoch=self.epoch)
            else:
                item = QueuedCommand(name=command, payload=payload)
            self.actions.put(item)

    def pause(self, reason="已暂停发送新目标", *, cancel_debug=True):
        with self.lock:
            self.armed = False
            if self.sequence is not None:
                self.sequence_state.update(running=False, status="动作已停止；不再发送后续步骤")
            self.sequence = None
            self.epoch += 1
            if cancel_debug:
                self.motion_revision += 1
            self.status = reason

    def emergency_stop(self):
        with self.lock:
            self.estop_event.set()
            self.pause("急停请求中：停止新目标，等待总线关力矩")

    def close(self):
        with self.lock:
            self.stop_event.set()
            if self.video_consumed is not None:
                self.video_consumed.set()
            self.pause("正在退出：停止新目标")

    def service_estop(self):
        with self.lock:
            if not self.estop_event.is_set():
                return
            self.faulted = True
            self.estop_event.clear()
        result = self.backend.emergency_stop() if self.backend else {}
        if self.connected:
            failures = [LABELS[n] for n in CHANNELS if not result.get(n, (False, ""))[0]]
            self.status = ("急停关力矩未确认：" + "、".join(failures) if failures
                           else "六路关力矩回读已确认；请检查实物并重新连接")
        else:
            self.status = "未连接总线；没有发送关力矩指令"
        self.emit(self.status)

    def run(self):
        try:
            while True:
                try:
                    self.service_estop()
                    if self.stop_event.is_set():
                        break
                    try:
                        action = self.actions.get(timeout=0.01)
                    except queue.Empty:
                        action = None
                    if action:
                        # 等待队列时可能刚收到急停，执行取出的命令前要再检查一次。
                        self.service_estop()
                        if self.stop_event.is_set():
                            break
                        try:
                            self.handle_queued(action)
                        except ValueError as exc:
                            self.pause(f"操作未执行：{exc}")
                            self.emit(self.status)
                    self.tick(time.monotonic())
                except Exception as exc:
                    self.faulted = True
                    self.pause(f"故障暂停：{exc}")
                    LOG.exception("控制器操作失败")
                    self.emit(self.status)
        finally:
            try:
                self.service_estop()
            except Exception:
                LOG.exception("退出前急停关力矩未确认")
            self.recorder.close()
            if self.backend:
                try:
                    self.backend.disconnect()
                except Exception:
                    LOG.exception("断开失败")
            self.connected = False

    def handle_queued(self, item: QueuedCommand):
        self.handle(item.name, item.payload, connection_id=item.connection_id, epoch=item.operation_epoch)

    def handle(self, command, payload, epoch=None, connection_id=None):
        if epoch is None:
            epoch = self.epoch
        if command == "save_base_snapshot" and connection_id is not None:
            if self.connection_id != connection_id:
                raise ValueError("连接已改变，请重新核对后保存基准快照")
        elif connection_id is not None and (self.connection_id != connection_id or not self.debug_can_send(epoch)):
            return
        if command == "connect":
            if self.connected:
                raise ValueError("请先断开当前总线")
            simulated, port = payload
            # 先用临时连接读取首帧反馈。若连接或回读失败，原来的录制和控制状态仍可保留。
            if simulated is not False or not isinstance(port, str) or not port.strip():
                raise ValueError("请选择真实 HLS 串口")
            backend = Project10Hand()
            try:
                backend.connect(port)
                feedback = backend.read_offsets()
                # 新串口仍由临时连接持有，此时结束旧录制若出错，也要释放新串口。
                self.stop_recording("连接总线")
                self.connection_id += 1
                self.config = copy.deepcopy(self.config)
                self.config["endpoints_confirmed"] = False
                self.backend = backend
                self.connected, self.faulted = True, False
                self.armed = False
                self.feedback = feedback
            except Exception:
                try:
                    backend.disconnect()
                except Exception:
                    LOG.exception("连接失败后清理临时总线未成功")
                raise
            self.status = "实机已连接并读取基准 · 尚未跟随"
            self.emit(self.status)
        elif command == "disconnect":
            self.pause("正在断开总线")
            self.service_estop()
            self.stop_recording("断开总线")
            self.connection_id += 1
            self.config["endpoints_confirmed"] = False
            if self.backend:
                self.backend.disconnect()
            self.connected = False
            self.status = "总线已断开"
            self.emit(self.status)
        elif command == "configure":
            if len(payload) == 2:
                cfg, confirmation_connection = payload
                revision = None
            else:
                cfg, confirmation_connection, revision = payload
            cfg = validate(cfg)
            self.stop_recording("应用配置")
            with self.lock:
                cfg["endpoints_confirmed"] = bool(
                    cfg["endpoints_confirmed"] and self.connected and not self.faulted
                    and not self.backend.simulated and confirmation_connection == self.connection_id
                    and revision == self.confirmation_revision)
                self.config = cfg
                self.confirmation_revision += 1
            self.planner = Planner(self.config)
            self.planned_observation = None
            self.emit("配置已应用，跟随保持暂停")
        elif command == "arm":
            if isinstance(payload, tuple):
                self.arm(*payload)
            else:
                self.arm(payload)
        elif command == "run_preset":
            self.start_sequence(*payload)
        elif command == "read":
            if not self.connected:
                raise ValueError("请先连接总线")
            self.feedback = self.backend.read_offsets()
            self.emit("只读舵机相对位置：" + str(self.feedback))
        elif command == "sample_position":
            name, connection_id, done, result = payload
            try:
                if not self.connected or self.faulted or connection_id != self.connection_id:
                    raise ValueError("连接已变化或存在故障，请重新连接后采集")
                if self.backend.simulated:
                    raise ValueError("模拟总线不能采集实机端点")
                if name not in CHANNELS:
                    raise ValueError("无效通道")
                self.feedback = self.backend.read_offsets()
                result.update(value=self.feedback[name], base=self.backend.base[name],
                              connection_id=self.connection_id)
            except Exception as exc:
                result["error"] = str(exc)
            finally:
                done.set()
        elif command == "reset_all":
            speed, epoch = payload
            if not self.debug_can_send(epoch):
                self.emit("全局复位已取消：连接、暂停或故障状态已变化")
                return
            if isinstance(speed, bool) or not isinstance(speed, int) or not 1 <= speed <= 60:
                raise ValueError("速度必须在 1–60")
            targets = self.backend.base.copy()
            if set(targets) != set(CHANNELS):
                raise ValueError("六路基准不完整，拒绝全局复位")
            self.feedback = self.backend.read_offsets()
            # 使用厂商的基准复位指令，标定时即使离基准超过普通单次移动的限幅，也可回到基准。
            if self.backend.reset_to_base(CHANNELS, speed=speed, can_send=lambda: self.debug_can_send(epoch)):
                self.feedback = self.backend.read_offsets()
                self.emit("全局复位已发送：六路回到当前基准；跟随保持暂停")
        elif command == "rebase":
            if not self.connected:
                raise ValueError("请先连接总线")
            self.pause("重设基准：跟随已暂停")
            self.stop_recording("重设基准")
            previous, new_base = self.backend.set_current_as_base()
            # 现在以当前位置为零点，先前确认的端点偏移都需要重新核对。
            self.refresh_after_rebase()
            drift = "，".join(f"{LABELS[name]}{new_base[name] - previous[name]:+d}" for name in CHANNELS)
            self.status = "基准已重设为当前姿态（各路零点漂移：" + drift + "）；端点确认已清除，请按新基准重新核对"
            self.emit(self.status)
        elif command in ("set_base", "base_here", "restore_base"):
            if not self.connected:
                raise ValueError("请先连接总线")
            name = payload[0] if command == "set_base" else payload
            if name not in CHANNELS:
                raise ValueError(f"无效舵机：{name}")
            self.pause("基准标定：跟随已暂停")
            self.stop_recording("基准标定")
            if command == "set_base":
                previous, new_base = self.backend.set_servo_base_value(name, payload[1])
            elif command == "base_here":
                previous, new_base = self.backend.set_current_as_servo_base(name)
            else:
                previous, new_base = self.backend.restore_startup_base(name)
            self.refresh_after_rebase()
            if previous == new_base:
                self.status = f"{LABELS[name]} 基准已是 {new_base} 步，未改动；端点确认已清除，请重新核对"
            else:
                self.status = f"{LABELS[name]} 基准 {previous} → {new_base} 步（改基准不驱动舵机）；端点确认已清除，请重新核对"
            self.emit(self.status)
        elif command in ("debug_move", "debug_read"):
            # 调试页由操作者给出绝对位置，手势跟随保持暂停，发送前仍须检查动作是否已取消。
            if not self.connected:
                raise ValueError("请先连接总线")
            if command == "debug_read":
                self.feedback = self.backend.read_offsets()
                self.emit("只读舵机相对位置：" + str(self.feedback))
                return
            targets, speed = payload
            self.feedback = self.backend.read_offsets()
            sent = self.backend.move_absolute(targets, speed, can_send=lambda: self.debug_can_send(epoch))
            if sent:
                if hasattr(self.backend, "last_feedback"):
                    self.feedback = self.backend.last_feedback.copy()
                self.emit("基准调试已发送：" + "，".join(f"{LABELS[n]}={v}" for n, v in targets.items()))
        elif command == "debug_reset":
            # 单通道与全局复位使用同一条厂商指令，停在远端标定点的舵机也能回到基准。
            if not self.connected:
                raise ValueError("请先连接总线")
            name = payload
            if name not in CHANNELS:
                raise ValueError(f"无效舵机：{name}")
            self.feedback = self.backend.read_offsets()
            if self.backend.reset_to_base([name], can_send=lambda: self.debug_can_send(epoch)):
                if hasattr(self.backend, "last_feedback"):
                    self.feedback = self.backend.last_feedback.copy()
                self.emit(f"{LABELS[name]} 已发送复位目标（回到基准）；跟随保持暂停")
        elif command == "save_base_snapshot":
            # 保存快照只记录当前基准，已有端点仍有效，跟随可继续。
            kind = payload
            if kind not in ("auto", "manual"):
                raise ValueError("快照类型无效")
            if not self.connected:
                raise ValueError("请先连接总线再保存基准快照")
            snapshot = _save_base_snapshot(self.backend, kind, persistent=kind == "manual")
            self.emit(("手动基准快照已保存：" if kind == "manual" else "自动快照已保存：")
                      + f"{snapshot['time']}（六路）")
        elif command in ("restore_base_snapshot", "delete_base_snapshot"):
            if not self.connected:
                raise ValueError("请先连接总线")
            kind, snapshot_id = payload
            if kind not in ("auto", "manual"):
                raise ValueError("快照类型无效")
            if command == "restore_base_snapshot":
                item, previous, new_base = _restore_base_snapshot(self.backend, kind, snapshot_id)
                try:
                    self.refresh_after_rebase()
                finally:
                    self.stop_recording("恢复基准快照")
                changed = "，".join(f"{LABELS[n]}{new_base[n] - previous[n]:+d}"
                                   for n in CHANNELS if previous[n] != new_base[n]) or "无变化"
                self.status = f"已恢复{kind}快照（{item['time']}）：{changed}；端点确认已清除"
            else:
                item = _remove_base_snapshot(self.backend, kind, snapshot_id)
                self.pause("删除快照：跟随已暂停")
                self.stop_recording("删除基准快照")
                self.status = f"已删除{kind}快照（{item['time']}）"
            self.emit(self.status)
        elif command == "record":
            if self.recorder.file:
                self.stop_recording("用户停止")
            else:
                path = self.recorder.start(self.planner.config, self.recording_meta(), self.config)
                self.emit("CSV与配置快照：" + str(path))
        elif command == "pause":
            self.emit(self.status)

    def refresh_after_rebase(self):
        with self.lock:
            self.invalidate_endpoints()
            self.feedback = {}
            self.last_feedback_time = 0.
            self.last_packet_at = None
            self.last_sent = {}
            self.limiter = None
        try:
            feedback = self.backend.read_offsets()
        except Exception as exc:
            raise RuntimeError(f"基准已更新，位置回读失败：{exc}。请重新读取并核对。") from exc
        with self.lock:
            self.feedback = feedback
            self.last_feedback_time = time.monotonic()

    def stop_recording(self, reason):
        if self.recorder.file is not None:
            self.recorder.close()
            self.emit(f"CSV录制已结束（{reason}）；需要继续时请重新点击录制")

    def recording_meta(self):
        """录制开始时记录 HLS 连接及输入来源，供回看时区分相机采集与视频回放。"""
        source = ("未连接总线（仅预览）" if not self.connected
                  else "HLS实机")
        obs = self.observation
        return {"schema_version": 1, "source": source, "simulated": False,
                "mapping_source": "user",
                "input_source": obs.source if obs is not None else "unknown",
                "input_simulated": obs.simulated if obs is not None else None,
                "armed": self.armed,
                "connection_id": self.connection_id}

    def arm(self, expected_epoch=None, expected_input=None, review=None):
        if self.sequence is not None:
            raise ValueError("请先停止当前动作，再启用手势跟随")
        epoch = self.epoch if expected_epoch is None else expected_epoch
        input_revision = self.input_revision if expected_input is None else expected_input
        if epoch != self.epoch or input_revision != self.input_revision:
            return
        if not self.connected or self.faulted or self.estop_event.is_set():
            raise ValueError("请先连接，并处理故障/急停状态")
        obs = self.observation
        if obs is None or not obs.valid or time.monotonic() - obs.captured > self.config["stale_seconds"]:
            raise ValueError("请先让所选手稳定出现在实时画面中")
        if obs.simulated:
            raise ValueError("回放输入禁止驱动实机")
        if self.missing_thumb_direction(obs):
            raise ValueError("请让手腕和拇指根部清晰入镜后再启用跟随")
        if not self.live_input(obs, time.monotonic()):
            raise ValueError("实时画面的左右手与已应用的选手设置不一致，请重开预览")
        reviewed = self.config.copy()
        if review is not None:
            if (review["connection_id"] != self.connection_id
                    or review["confirmation_revision"] != self.confirmation_revision):
                raise ValueError("连接、基准或配置已变化，请重新核对")
            if review.get("confirmed") is True:
                reviewed["endpoints_confirmed"] = True
        cfg = validate(reviewed, for_live=True)
        invalid = [LABELS[n] for n, item in cfg["channels"].items() if item["enabled"] and
                   any(abs(self.backend.base[n] + item[key]) > POSITION_LIMIT
                       for key in ("open_delta", "closed_delta"))]
        if invalid:
            raise ValueError("当前基准加端点超出绝对位置范围：" + "、".join(invalid))
        self.stop_recording("启用跟随并重建映射")
        self.planner = Planner(cfg)
        self.feedback = self.backend.read_offsets()
        self.last_feedback_time = time.monotonic()
        self.last_send_time = 0.
        self.last_packet_at = None
        active = {n: self.feedback[n] for n, item in cfg["channels"].items() if item["enabled"]}
        # 从舵机回读的位置开始限制变化速度，避免启用跟随时目标突跳。
        self.limiter = SlewLimiter(active, cfg["max_delta_per_second"], time.monotonic())
        self.last_sent = active.copy()
        self.planned_observation = None
        self.armed_hand = obs.hand
        with self.lock:
            if (epoch != self.epoch or input_revision != self.input_revision
                    or not self.live_input(self.observation, time.monotonic())
                    or self.stop_event.is_set() or self.estop_event.is_set()):
                return
            self.config["endpoints_confirmed"] = True
            self.armed = True
            self.status = "实机跟随中"
            self.emit(self.status)

    def debug_can_send(self, epoch):
        """手动调试可在启用跟随前进行，目标由操作者给出，无需手势画面。

        操作代号已变、连接断开、总线故障、急停或退出时，取消尚未发出的指令。
        """
        with self.lock:
            return (epoch == self.epoch and self.connected and not self.faulted
                    and not self.estop_event.is_set() and not self.stop_event.is_set())

    def can_send(self, epoch):
        """核对跟随指令能否发送。锁只保护状态检查，串口读写期间界面仍可请求暂停。

        底层会在回读和组包后再次核对，已经发出的指令无法撤回。
        """
        with self.lock:
            if (epoch != self.epoch or not self.connected or not self.armed or self.faulted
                    or self.estop_event.is_set() or self.stop_event.is_set()):
                return False
            obs = self.observation
            if not self.live_input(obs, time.monotonic()) or obs.hand != self.armed_hand:
                self.pause("跟随已暂停：发送前发现手丢失/切换或画面过期，请重新启用")
                self.planner.reset()
                self.emit(self.status)
                return False
            return True

    def tick(self, now):
        if self.sequence is not None:
            self.advance_sequence(now)
        with self.lock:
            obs = self.observation
            epoch = self.epoch
            video_consumed = self.video_consumed
        if obs is None:
            return
        if self.armed and (not self.live_input(obs, now) or obs.hand != self.armed_hand):
            self.pause("跟随已暂停：手丢失/切换或画面过期，请检查后重新启用")
            self.planner.reset()
            self.emit(self.status)
        try:
            if obs is not self.planned_observation:
                self.plan(obs)
        finally:
            if video_consumed is not None and not video_consumed.is_set():
                video_consumed.set()
        if not self.armed or self.estop_event.is_set():
            return
        if self.targets:
            self.dispatch(now, epoch)
        if self.armed and now - self.last_feedback_time >= FEEDBACK_INTERVAL:
            self.feedback = self.backend.read_offsets()
            self.last_feedback_time = time.monotonic()

    def start_sequence(self, payload, epoch):
        if not self.debug_can_send(epoch):
            self.emit("动作运行已取消：连接、暂停或故障状态已变化")
            return
        if (payload["connection_id"] != self.connection_id
                or payload["bases"] != self.backend.base):
            raise ValueError("连接或基准已变化，请重新核对后运行动作")
        steps = validate_sequence(payload["steps"])
        speed = payload["speed"]
        if isinstance(speed, bool) or not isinstance(speed, int) or not 1 <= speed <= 60:
            raise ValueError("动作速度须为 1–60 的整数")
        if set(self.backend.base) != set(CHANNELS):
            raise ValueError("六路基准不完整，拒绝运行动作")
        # 首次运动前校验全部步骤，避免走到一半才发现后续目标无效。
        for i, step in enumerate(steps, 1):
            if any(abs(self.backend.base[n] + d) > 20000 for n, d in step["deltas"].items()):
                raise ValueError(f"第 {i} 步的基准加偏移超过绝对 ±20000 步")
        sequence = dict(payload, steps=steps, index=0, next_at=0., epoch=epoch)
        self.stop_recording("手动运行动作")
        with self.lock:
            if not self.debug_can_send(epoch):
                return
            self.sequence = sequence
            self.sequence_state = dict(running=True, name=payload["name"], step=0,
                                       total=len(steps), status="准备发送第 1 步")
            self.status = f"动作运行中：{payload['name']}；手势跟随暂停"
        self.emit(self.status)

    def sequence_can_send(self, sequence):
        return (self.sequence is sequence and self.debug_can_send(sequence["epoch"])
                and self.connection_id == sequence["connection_id"]
                and self.backend.base == sequence["bases"])

    def advance_sequence(self, now):
        sequence = self.sequence
        if sequence is None:
            return
        if not self.sequence_can_send(sequence):
            self.pause("动作已取消：连接、基准或控制状态已变化")
            self.emit(self.status)
            return
        if now < sequence["next_at"]:
            return
        self.feedback = self.backend.read_offsets()
        if set(self.feedback) != set(CHANNELS):
            raise RuntimeError("动作反馈未读齐，停止后续步骤")
        if not self.sequence_can_send(sequence):
            return
        index = sequence["index"]
        if index == len(sequence["steps"]):
            with self.lock:
                if not self.sequence_can_send(sequence):
                    return
                self.sequence = None
                self.sequence_state.update(running=False, status="全部步骤已发送；跟随保持暂停")
                self.status = f"动作 {sequence['name']} 全部步骤已发送；请观察实物结果"
            self.emit(self.status)
            return
        step = sequence["steps"][index]
        sent = self.backend.move(step["deltas"], sequence["speed"],
                                 can_send=lambda: self.sequence_can_send(sequence))
        if not sent or not self.sequence_can_send(sequence):
            if self.sequence is sequence:
                self.pause("动作发送已取消；不再发送后续步骤")
            return
        with self.lock:
            if not self.sequence_can_send(sequence):
                return
            sequence["index"] += 1
            # 用下次执行时刻表示停留，让控制线程在间隔内仍可处理急停或断开。零停留也要遵守发送频率。
            sequence["next_at"] = max(now, time.monotonic()) + max(step["wait"], 1 / self.config["send_hz"])
            self.last_sent = dict(step["deltas"])
            self.sequence_state.update(step=index + 1,
                status=f"第 {index + 1}/{len(sequence['steps'])} 步已发送，停留 {step['wait']:g} 秒")
        self.emit(f"动作 {sequence['name']}：" + self.sequence_state["status"])

    def plan(self, obs):
        """将当前观测映射为目标位置，跟随和预览共用这一步。"""
        self.planned_observation = obs
        cfg = self.planner.config
        planned, stable = self.planner.update(obs)
        with self.lock:
            self.values = (self.planner.filtered or {}).copy()
            self.stable_gesture = stable
            self.targets = servo_targets(planned, cfg) if planned else {}
        self.recorder.write(obs, self.targets, self.status,
                            sent=self.last_sent if self.armed and self.last_packet_at is not None else None,
                            sent_at=self.last_packet_at if self.armed else None,
                            feedback=self.feedback if self.armed else None,
                            feedback_at=self.last_feedback_time if self.armed else None)

    def dispatch(self, now, epoch):
        if now - self.last_send_time < 1 / self.config["send_hz"]:
            return
        proposed = self.limiter.update(self.targets, now)
        if proposed == self.last_sent:
            return
        if not self.armed or self.estop_event.is_set() or self.stop_event.is_set():
            return
        sent = self.backend.move(proposed, int(self.config["speed"]), can_send=lambda: self.can_send(epoch))
        if not sent:
            return
        if hasattr(self.backend, "last_feedback"):
            self.feedback = self.backend.last_feedback.copy()
            self.last_feedback_time = getattr(self.backend, "feedback_at", time.monotonic())
        self.last_sent = proposed
        self.last_packet_at = time.monotonic()
        self.last_send_time = now
