from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime

from .config import CHANNELS, ENVELOPE_ENABLED, LIMITS, POSITION_LIMIT, ROOT, SERVO_IDS, check_connection_envelope

LOG = logging.getLogger(__name__)

# Rolling snapshots mirror the vendor's auto history limit (keeps the newest 2).
AUTO_SNAPSHOT_LIMIT = 2
# Manual snapshots persist to a local JSON file (the vendored config must stay
# byte-identical, so this lives under logs/) and survive reconnects.
MANUAL_SNAPSHOT_LIMIT = 50


def _snapshot_file():
    # Module-level ROOT lookup (not a constant) so tests can monkeypatch it.
    return ROOT / "logs" / "base_snapshots.json"


def _load_manual_snapshots(*, strict=False):
    """Manual snapshots saved by earlier connections, newest last; fail open."""
    try:
        data = json.loads(_snapshot_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError("手动快照读取失败，已保留原文件") from exc
        LOG.exception("基准快照文件读取失败，按空处理：%s", _snapshot_file())
        return []
    if not isinstance(data, list):
        if strict:
            raise ValueError("手动快照文件格式无效，已保留原文件")
        return []
    clean = []
    seen_ids = set()
    for index, item in enumerate(data):
        try:
            record = {"time": str(item["time"]), "source": str(item.get("source", "manual")),
                      "positions": {name: _checked_base(name, item["positions"][name], POSITION_LIMIT)
                                    for name in CHANNELS}}
        except (AttributeError, KeyError, TypeError, ValueError):
            continue  # skip corrupt entries instead of rejecting the whole file
        snapshot_id = item.get("id")
        if not isinstance(snapshot_id, str) or not snapshot_id or snapshot_id in seen_ids:
            # The original row distinguishes identical legacy snapshots without rewriting the file.
            identity = json.dumps([index, record], sort_keys=True)
            snapshot_id = uuid.uuid5(uuid.NAMESPACE_OID, identity).hex
            while snapshot_id in seen_ids:
                snapshot_id = uuid.uuid5(uuid.NAMESPACE_OID, snapshot_id).hex
        seen_ids.add(snapshot_id)
        clean.append(dict(record, id=snapshot_id))
    return clean


@contextmanager
def _manual_snapshot_lock():
    """Lock a stable sidecar: replacing the JSON file must not replace the lock."""
    path = _snapshot_file().with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as lock:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                acquire = lambda: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deadline = time.monotonic() + .25
            while True:
                try:
                    acquire()
                    break
                except (PermissionError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise ValueError("手动快照正由另一个控制台使用，请重试") from None
                    time.sleep(.01)
            yield
    except OSError as exc:
        raise ValueError("无法访问手动快照文件，请检查目录权限") from exc


def _persist_manual_snapshots(history):
    """Replace the JSON only after the complete update is written under the file lock."""
    path = _snapshot_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(history[-MANUAL_SNAPSHOT_LIMIT:],
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        LOG.exception("基准快照写入本地文件失败（本次连接内存仍有效）：%s", path)
        return False


def _checked_base(name, value, limit):
    """Shared baseline validation, mirroring vendor set_servo_base rules."""
    if name not in CHANNELS:
        raise ValueError(f"无效舵机：{name}")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("基准必须是整数")
    try:
        new_base = int(value)
    except (TypeError, ValueError):
        raise ValueError("基准必须是整数") from None
    if not -limit <= new_base <= limit:
        raise ValueError(f"基准必须在 ±{limit} 步内")
    return new_base


def _save_base_snapshot(backend, source, persistent):
    """Record the current six-servo baseline as a session snapshot.

    Auto history keeps the latest two in memory. Manual history is stored
    in the project's own snapshot file and survives reconnects.
    """
    positions = {name: _checked_base(name, value, POSITION_LIMIT)
                 for name, value in backend.base.items()}
    if set(positions) != set(CHANNELS):
        raise RuntimeError("基准数据不完整，拒绝保存快照")
    key = "manual" if persistent else "auto"
    snapshot = {"id": uuid.uuid4().hex, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": source, "positions": positions}
    if persistent:
        with _manual_snapshot_lock():
            updated = (_load_manual_snapshots(strict=True) + [snapshot])[-MANUAL_SNAPSHOT_LIMIT:]
            if not _persist_manual_snapshots(updated):
                raise ValueError("无法写入手动基准快照，原记录已保留")
            backend.base_history[key] = updated
    else:
        backend.base_history[key] = (backend.base_history[key] + [snapshot])[-AUTO_SNAPSHOT_LIMIT:]
    return snapshot


def _snapshot_index(history, snapshot_id):
    if isinstance(snapshot_id, str) and snapshot_id:
        for index, item in enumerate(history):
            if item["id"] == snapshot_id:
                return index
    raise ValueError("快照已失效，请重新选择")


def _restore_base_snapshot(backend, key, snapshot_id):
    """Restore one stored snapshot onto the live baseline (no motion)."""
    if key == "manual":
        with _manual_snapshot_lock():
            backend.base_history[key] = _load_manual_snapshots(strict=True)
    history = backend.base_history[key]
    item = history[_snapshot_index(history, snapshot_id)]
    positions = item.get("positions", {})
    restored = {name: _checked_base(name, positions[name], POSITION_LIMIT)
                for name in CHANNELS if name in positions}
    if set(restored) != set(CHANNELS):
        raise ValueError("该基准历史没有完整六路数据")
    previous = backend.base.copy()
    for name, value in restored.items():
        backend.base[name] = value
        if getattr(backend, "core", None) is not None:
            backend.core.base_positions[name] = value
    return item, previous, backend.base.copy()


def _remove_base_snapshot(backend, key, snapshot_id):
    if key == "manual":
        with _manual_snapshot_lock():
            current = _load_manual_snapshots(strict=True)
            backend.base_history[key] = current
            updated = list(current)
            item = updated.pop(_snapshot_index(current, snapshot_id))
            if not _persist_manual_snapshots(updated):
                raise ValueError("无法写入手动基准快照，原记录已保留")
            backend.base_history[key] = updated
    else:
        history = backend.base_history[key]
        item = history.pop(_snapshot_index(history, snapshot_id))
    return item


class Project10Hand:
    """Use the copied core; do not reimplement the HLS wire protocol."""
    simulated = False

    def __init__(self):
        self.connected = False
        self.core = None
        self.startup_base = {}
        # Session-only auto history (rolls, newest 2). Manual history is loaded
        # from the local snapshot file so reconnects no longer lose it.
        self.base_history = {"auto": [], "manual": _load_manual_snapshots()}

    def _load(self):
        if self.core is None:
            path = ROOT / "vendor" / "project10" / "control_core.py"
            spec = importlib.util.spec_from_file_location("gesture_project10_core", path)
            core = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = core
            spec.loader.exec_module(core)
            core.print = lambda *args, **kwargs: LOG.debug(" ".join(map(str, args)))
            if core.SERVO_CONFIG != SERVO_IDS:
                raise RuntimeError("Project10硬件映射与本项目不一致，禁止连接")
            # Per-channel envelope from config/offset_limits.json replaces the
            # stale vendor table in memory only; the vendored file stays
            # byte-identical. The guard switch uses the vendor's own
            # TEST_LIMIT_MODE flag: when the envelope is OFF every channel's
            # get_offset_limit() returns the global ±POSITION_LIMIT only.
            for name in CHANNELS:
                core.SERVO_OFFSET_LIMITS[name] = {"min": -LIMITS[name], "max": LIMITS[name],
                                                  "calibrated": True}
            core.TEST_LIMIT_MODE = not ENVELOPE_ENABLED
            self.core = core
        return self.core

    def connect(self, port):
        check_connection_envelope()
        core = self._load()
        with core.SERVO_LOCK:
            ok, message = core.connect_serial(port)
            if not ok:
                raise RuntimeError(message)
            if set(core.base_positions) != set(CHANNELS):
                core.disconnect_serial()
                raise RuntimeError("未读齐六个舵机的基准；检查供电、端口和ID")
            try:
                self.base = {n: _checked_base(n, core.base_positions[n], POSITION_LIMIT) for n in CHANNELS}
            except ValueError:
                core.disconnect_serial()
                raise
            self.startup_base = self.base.copy()
        self.base_history = {"auto": [], "manual": _load_manual_snapshots()}
        self.connected = True
        return self.base.copy()

    def read_offsets(self):
        if not self.connected:
            raise RuntimeError("串口未连接")
        with self.core.SERVO_LOCK:
            current = self.core.read_all_servo_pos()
        if set(current) != set(CHANNELS):
            raise RuntimeError("反馈未读齐，停止跟随")
        self.feedback_at = time.monotonic()
        return {name: current[name] - self.base[name] for name in CHANNELS}

    def _stationary_positions(self, selected):
        """Read position and motion feedback together under the caller's serial lock."""
        for name in selected:
            position, moving = self.core.read_feedback(name)
            if position is None or moving is None:
                raise RuntimeError("反馈未读齐，拒绝重设基准")
            if moving:
                raise ValueError(f"{name} 仍在运动，请等待静止后再记录基准")
        # The vendor reads position before the moving flag. Take the final position
        # after that flag cleared, in case this was the servo's last moving sample.
        current = self.core.read_all_servo_pos()
        if set(current) != set(CHANNELS):
            raise RuntimeError("反馈未读齐，拒绝重设基准")
        return current

    def set_current_as_base(self):
        """Record the current physical pose as this connection's new baseline.

        Project10 persists baseline history into its config file; project16 keeps
        the vendored copy byte-identical (hash-checked by --check), so the anchor
        stays session state in memory — a fresh connect re-reads it anyway.
        Validation mirrors the vendor's set_servo_base, and the swap is atomic:
        an incomplete read or an out-of-range position leaves every base as-is.
        """
        if not self.connected:
            raise RuntimeError("串口未连接")
        core = self.core
        with core.SERVO_LOCK:
            current = self._stationary_positions(CHANNELS)
            for name, value in current.items():
                if not -core.POSITION_LIMIT <= int(value) <= core.POSITION_LIMIT:
                    raise RuntimeError(f"{name} 当前位置 {value} 超出 ±{core.POSITION_LIMIT}，拒绝重设基准")
            previous = self.base.copy()
            for name, value in current.items():
                core.base_positions[name] = int(value)
            self.base = core.base_positions.copy()
        return previous, self.base.copy()

    def set_servo_base_value(self, name, value):
        """Set one servo's baseline to an explicit step value; no motion.

        Same rationale as set_current_as_base: session state in memory, the
        vendored config file stays byte-identical.
        """
        if not self.connected:
            raise RuntimeError("串口未连接")
        new_base = _checked_base(name, value, self.core.POSITION_LIMIT)
        with self.core.SERVO_LOCK:
            if name not in self.core.base_positions:
                raise RuntimeError(f"{name} 没有基准数据")
            previous = self.base[name]
            self.core.base_positions[name] = new_base
            self.base = self.core.base_positions.copy()
        return previous, new_base

    def set_current_as_servo_base(self, name):
        if not self.connected:
            raise RuntimeError("串口未连接")
        with self.core.SERVO_LOCK:
            if name not in CHANNELS:
                raise ValueError(f"无效舵机：{name}")
            current = self._stationary_positions((name,))
            return self.set_servo_base_value(name, current[name])

    def restore_startup_base(self, name):
        if name not in self.startup_base:
            raise ValueError(f"{name} 没有本次启动基准")
        return self.set_servo_base_value(name, self.startup_base[name])

    def move(self, deltas, speed, *, can_send=None):
        if not self.connected:
            raise RuntimeError("串口未连接")
        core = self.core
        absolute = {}
        for name, delta in deltas.items():
            if name not in CHANNELS or isinstance(delta, bool) or not isinstance(delta, int):
                raise ValueError("舵机目标必须为已知通道的整数相对步数")
            ok, reason = core.check_offset_limit(name, delta)
            if not ok:
                raise ValueError(reason)
            target = self.base[name] + delta
            if abs(target) > core.POSITION_LIMIT:
                raise ValueError("锚点加偏移超过绝对位置范围，拒绝而非截断")
            absolute[name] = target
        # A valid configured envelope does not replace communication feedback.
        self.last_feedback = self.read_offsets()
        if can_send is not None and not can_send():
            return False
        with core.SERVO_LOCK:
            ok, detail = core.move_to_absolute_positions(
                absolute, speed=speed, wait_for_settle=False, can_send=can_send)
        if not ok:
            raise RuntimeError(str(detail))
        return detail is not None

    def move_absolute(self, targets, speed, *, can_send=None):
        """Baseline-debug motion: absolute servo positions via the vendor path.

        The vendor's move_to_absolute_positions already validates against
        ±POSITION_LIMIT and the per-servo offset envelope relative to the
        current position, and runs its own second feedback read plus final
        can_send gate; feedback completeness there fails closed.
        """
        if not self.connected:
            raise RuntimeError("串口未连接")
        core = self.core
        absolute = {}
        for name, target in targets.items():
            if name not in CHANNELS or isinstance(target, bool) or not isinstance(target, int):
                raise ValueError("目标必须为已知通道的整数绝对步数")
            absolute[name] = target
        self.last_feedback = self.read_offsets()
        # Envelope gate relative to the CURRENT position, mirroring the vendor's
        # move_to_absolute_positions validation. A rejected target must be a
        # clean ValueError: the controller pauses on ValueError but treats a
        # RuntimeError as a bus fault that locks the connection until reconnect
        # — that is how a debug slider overshoot used to take the page down.
        for name, target in absolute.items():
            offset = target - self.base[name] - self.last_feedback[name]
            ok, reason = core.check_offset_limit(name, offset)
            if not ok:
                raise ValueError(reason)
        if can_send is not None and not can_send():
            return False
        with core.SERVO_LOCK:
            ok, detail = core.move_to_absolute_positions(
                absolute, speed=speed, wait_for_settle=False, can_send=can_send)
        if not ok:
            raise RuntimeError(str(detail))
        return detail is not None

    def reset_to_base(self, names, *, speed=None, can_send=None):
        """Return servos to their CURRENT base via the vendor's trusted reset
        path (send_reset, using the configured reset speed unless specified).

        The per-command envelope check deliberately does not apply here: a
        servo driven far out during endpoint calibration could otherwise never
        come back in one envelope-sized step. Safety holds because the only
        allowed targets are the live base values themselves — never arbitrary
        positions — and the vendor treats base reset as a trusted operation.
        """
        if not self.connected:
            raise RuntimeError("串口未连接")
        targets = {}
        for name in names:
            if name not in CHANNELS:
                raise ValueError(f"无效舵机：{name}")
            if name not in self.base:
                raise ValueError(f"{name} 没有基准数据")
            targets[name] = _checked_base(name, self.base[name], POSITION_LIMIT)
        self.last_feedback = self.read_offsets()
        if can_send is not None and not can_send():
            return False
        with self.core.SERVO_LOCK:
            sent = self.core.send_reset(targets, speed=speed, can_send=can_send)
            if sent is None:
                return False
            if not sent:
                raise RuntimeError("复位指令发送失败；请检查串口与供电")
        return True

    def emergency_stop(self):
        if self.core is None or not self.connected:
            return {}
        with self.core.SERVO_LOCK:
            result = self.core.emergency_stop_torque_off()
            for name, (ok, message) in list(result.items()):
                if not ok:
                    continue
                value, comm, error = self.core.packetHandler.read1ByteTxRx(
                    self.core.SERVO_CONFIG[name], self.core.HLS_TORQUE_ENABLE)
                if comm != self.core.COMM_SUCCESS or error or value != 0:
                    result[name] = (False, "关力矩回读未确认；请检查实物与供电")
                else:
                    result[name] = (True, "关力矩寄存器回读为0")
            return result

    def disconnect(self):
        if self.core is not None:
            with self.core.SERVO_LOCK:
                ok, detail = self.core.disconnect_serial()
            if not ok:
                raise RuntimeError(detail)
        self.connected = False
        self.base_history["auto"] = []
