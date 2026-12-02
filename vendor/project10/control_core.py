# 软体手舵机相对变化量控制系统
# 舵机：3根手指 + 3个大拇指舵机，共6个，HLS协议
# 功能：相对变化量控制、命名动作预设、参数检查、漂移诊断、抓取临界标定
import sys
import time
import json
import csv
import os
import shutil
import threading
import queue
import traceback
import tkinter as tk
from tkinter import ttk, messagebox
from serial.tools import list_ports
from pathlib import Path
from datetime import datetime
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError):
    pass
# 本地 scservo_sdk 就在本项目目录下。显式把本目录放到导入路径最前面，
# 既不依赖任何用户机器上的绝对路径，也不会被旧项目里的未修复 SDK 遮蔽。
PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
from scservo_sdk import *

# ===================== 全局配置 =====================
SERVO_CONFIG = {
    "thumb_root": 6,
    "thumb_mid": 8,
    "thumb_tip": 5,
    "index": 7,
    "middle": 4,
    "ring": 9
}

SERVO_SPEED = 60
# 多舵机同步时降低速度，减少电流峰值和互相带动造成的回弹。
SYNC_STEP_SPEED = 50
SETTLE_POLL_INTERVAL = 0.05
SETTLE_POSITION_TOLERANCE = 100
RESET_RETRY_COUNT = 2
RESET_TIMEOUT = 15.0
RESET_SPEED = 45
# 上面三个速度是实机验证过的默认值。调试台可以临时调，但不得越过这个上限，
# 免得把没测过的速度直接下发到舵机。
MAX_SAFE_SPEED = SERVO_SPEED
DEFAULT_MOTION_SPEEDS = {
    "single": SERVO_SPEED,
    "sync": SYNC_STEP_SPEED,
    "reset": RESET_SPEED,
}
# 运行时的实际速度；默认沿用上面的验证值。
MOTION_SPEEDS = dict(DEFAULT_MOTION_SPEEDS)
SERVO_ACCEL = 50
SERVO_TORQUE = 500
STABILIZE_TIME = 0.5
SYNC_WRITE_ADDR = HLS_ACC
SYNC_WRITE_LEN = 7
STEP_DELTA = 1000
POSITION_LIMIT = 20000
BASE_HISTORY_LIMIT = 2
# 用户手动标定临时锚点极限时打开；标定完成后必须改回 False。
TEST_LIMIT_MODE = False
UNSAFE_GUARD_OFFSET = 1000
SERVO_OFFSET_LIMITS = {
    "thumb_root": {"min": -6200, "max": 6200, "calibrated": True},
    "thumb_mid": {"min": -4500, "max": 4500, "calibrated": True},
    "thumb_tip": {"min": -6600, "max": 6600, "calibrated": True},
    "index": {"min": -8000, "max": 8000, "calibrated": True},
    "middle": {"min": -9000, "max": 9000, "calibrated": True},
    "ring": {"min": -8500, "max": 8500, "calibrated": True},
}
MIDDLE_STATUS_INTERVAL = 1.0
MIDDLE_POSITION_INTERVAL = 0.2
# 电压原始值按 0.1V 一格（65 ≈ 6.5V）。2026-09-17 实测把供电提到 7V 后
# thumb_tip 联合动作回弹明显减少，确认低供电是回弹主因之一；
# 低于该阈值只在调试台告警，不阻断运动，阈值以后按实机数据再调。
LOW_VOLTAGE_RAW = 66
# 预设里 -1 表示“运行时询问”。GUI 模式无法用终端 input，改为弹窗询问；
# 用户取消或填了非法值时，退回这个默认停留秒数（与旧行为一致）。
RUNTIME_ASK_WAIT_DEFAULT = 1.0
# 运行期交互回调：GUI 模式由 soft_hand_gui 注册；CLI 模式保持 None，回落到终端询问。
GUI_PROMPTS = {
    "ask_wait_seconds": None,       # () -> float | None
    "confirm_sequence_stop": None,  # (reasons: list[str]) -> bool；2026-09-19 起序列不再拦停，此键暂不触发
}

DIAGNOSTIC_CSV = Path(__file__).resolve().with_name("middle_drift_log.csv")
CONFIG_DIR = PROJECT_DIR / "config"
GRIP_CONFIG_FILE = CONFIG_DIR / "servo_grip_config.json"
GRIP_LOG_FILE = Path(__file__).resolve().with_name("grip_calibration_log.csv")

base_positions = {}
startup_base_positions = {}
SERVO_LOCK = threading.RLock()
BUSY_EVENT = threading.Event()
CALIBRATION_STOP_EVENT = threading.Event()

BAUD_CODES = {
    0: "1 Mbps",
    1: "0.5 Mbps",
    2: "250 kbps",
    3: "128 kbps",
    4: "115200 bps",
    5: "76800 bps",
    6: "57600 bps",
    7: "38400 bps",
}

# ===================== 串口连接 =====================
SERIAL_PORT = None
portHandler = None
packetHandler = None
groupSyncWrite = None


def list_serial_ports():
    return [item.device for item in list_ports.comports()]


def connect_serial(port_name):
    global SERIAL_PORT, portHandler, packetHandler, groupSyncWrite
    if portHandler is not None and portHandler.is_open:
        return False, "串口已连接，请先断开"
    if not port_name:
        return False, "请选择串口"

    try:
        portHandler = PortHandler(port_name)
        if not portHandler.openPort():
            portHandler = None
            return False, f"串口打开失败：{port_name}"
        else:
            packetHandler = hls(portHandler)
            groupSyncWrite = GroupSyncWrite(packetHandler, SYNC_WRITE_ADDR, SYNC_WRITE_LEN)
            if not portHandler.setBaudRate(1000000):
                portHandler.closePort()
                portHandler = None
                packetHandler = None
                groupSyncWrite = None
                return False, "波特率设置失败（HLS默认1Mbps）"
            SERIAL_PORT = port_name
            print(f"✅ 串口初始化成功（{port_name}，1Mbps）")
            record_base_position()
            return True, "已连接并记录基准位置"
    except Exception as exc:
        try:
            if portHandler is not None and portHandler.is_open:
                portHandler.closePort()
        except Exception:
            pass
        portHandler = None
        packetHandler = None
        groupSyncWrite = None
        return False, f"连接失败：{exc}"


def disconnect_serial():
    global SERIAL_PORT, portHandler, packetHandler, groupSyncWrite
    if portHandler is None:
        return True, "串口未连接"
    try:
        portHandler.closePort()
        return True, "串口已断开"
    except Exception as exc:
        return False, f"断开串口失败：{exc}"
    finally:
        SERIAL_PORT = None
        portHandler = None
        packetHandler = None
        groupSyncWrite = None
        base_positions.clear()
        startup_base_positions.clear()


# ===================== 位置读取与基准记录 =====================
def get_offset_limit(name):
    """返回按舵机配置的相对偏移范围；测试模式只保留全局位置限幅。"""
    if TEST_LIMIT_MODE:
        return -POSITION_LIMIT, POSITION_LIMIT, True

    limits = SERVO_OFFSET_LIMITS.get(name, {})
    if not limits.get("calibrated", False):
        return -UNSAFE_GUARD_OFFSET, UNSAFE_GUARD_OFFSET, False
    return (
        int(limits.get("min", -UNSAFE_GUARD_OFFSET)),
        int(limits.get("max", UNSAFE_GUARD_OFFSET)),
        True,
    )

def check_offset_limit(name, delta):
    minimum, maximum, calibrated = get_offset_limit(name)
    if delta < minimum or delta > maximum:
        label = "已标定范围" if calibrated else "未标定保护范围"
        return False, f"{name}: 变化量 {delta:+} 超出{label} [{minimum:+}, {maximum:+}]"
    return True, ""

# ===================== 运动速度 =====================
def get_motion_speed(kind):
    """返回某个运动场景当前生效的速度。"""
    return int(MOTION_SPEEDS.get(kind, SERVO_SPEED))

def resolve_speed(speed, kind="single"):
    """未指定速度时用运行时默认值；指定了则夹到 1~MAX_SAFE_SPEED。"""
    if speed is None:
        return get_motion_speed(kind)
    try:
        value = int(speed)
    except (TypeError, ValueError):
        return get_motion_speed(kind)
    return max(1, min(MAX_SAFE_SPEED, value))

def set_motion_speed(kind, value):
    """调试台入口：只接受上限内的整数，越界不默默忽略。"""
    if kind not in MOTION_SPEEDS:
        return False, f"未知速度类型：{kind}"
    try:
        speed = int(float(value))
    except (TypeError, ValueError):
        return False, "速度必须是整数"
    if not 1 <= speed <= MAX_SAFE_SPEED:
        return False, f"速度应在 1~{MAX_SAFE_SPEED}（实机验证上限）"
    MOTION_SPEEDS[kind] = speed
    return True, speed

def reset_motion_speeds():
    """回到代码里写死的实机验证默认速度。"""
    MOTION_SPEEDS.update(DEFAULT_MOTION_SPEEDS)

def save_motion_speeds():
    """把运行时速度写进配置；写盘失败返回 False，调用方不得报已保存。"""
    GRIP_DATA["motion_speeds"] = {
        kind: int(value) for kind, value in MOTION_SPEEDS.items()
    }
    if not save_grip_data():
        return False, "运动速度写入配置失败"
    return True, "运动速度已保存"

def apply_saved_motion_speeds():
    """把配置里的速度装进运行时表，越界或非法的值一律沿用默认。"""
    saved = GRIP_DATA.get("motion_speeds", {})
    if not isinstance(saved, dict):
        print("⚠️  配置中的 motion_speeds 不是字典，沿用默认运动速度")
        reset_motion_speeds()
        return
    for kind, default in DEFAULT_MOTION_SPEEDS.items():
        if kind not in saved:
            continue
        try:
            value = int(saved[kind])
        except (TypeError, ValueError):
            print(f"⚠️  配置速度 {kind}={saved[kind]} 无效，沿用默认 {default}")
            MOTION_SPEEDS[kind] = default
            continue
        if 1 <= value <= MAX_SAFE_SPEED:
            MOTION_SPEEDS[kind] = value
        else:
            print(f"⚠️  配置速度 {kind}={value} 超出 1~{MAX_SAFE_SPEED}，沿用默认 {default}")
            # 这里必须真的写回默认值，否则提示语与实际行为不一致。
            MOTION_SPEEDS[kind] = default

def read_all_servo_pos():
    result = {}
    id_to_name = {sid: name for name, sid in SERVO_CONFIG.items()}
    id_list = list(id_to_name.keys())
    group_sync = GroupSyncRead(packetHandler, HLS_PRESENT_POSITION_L, 2)
    for sid in id_list:
        if not group_sync.addParam(sid):
            print(f"  ⚠️  ID {sid} 加入同步读失败")
    comm = group_sync.txRxPacket()
    if comm != COMM_SUCCESS:
        print(f"  ❌ 同步读通信失败：{packetHandler.getTxRxResult(comm)}")
        group_sync.clearParam()
        return result
    for sid in id_list:
        if group_sync.isAvailable(sid, HLS_PRESENT_POSITION_L, 2):
            raw = group_sync.getData(sid, HLS_PRESENT_POSITION_L, 2)
            result[id_to_name[sid]] = packetHandler.scs_tohost(raw, 15)
        else:
            print(f"  ⚠️  {id_to_name[sid]}(ID {sid}) 数据不可用")
    group_sync.clearParam()
    return result

def record_base_position():
    global base_positions, startup_base_positions
    if not portHandler or not portHandler.is_open:
        base_positions = {}
        startup_base_positions = {}
        return base_positions
    time.sleep(0.8)
    print("🔌 上电自动读取所有舵机当前位置作为复位基准...")
    base_positions = read_all_servo_pos()
    startup_base_positions = dict(base_positions)
    if len(base_positions) == len(SERVO_CONFIG):
        for name, pos in base_positions.items():
            print(f"  ✅ {name:<12} (ID{SERVO_CONFIG[name]:>2}) = {pos}步")
        print("✅ 基准位置记录完成，复位功能可用")
    else:
        print("⚠️  部分舵机读取失败，复位功能可能异常")
    print("=" * 50)
    return base_positions

def save_base_history_snapshot(source="manual", persistent=False):
    """保存基准快照；自动快照最多保留两条，手动快照永久保留。"""
    positions = {name: int(base_positions[name]) for name in SERVO_CONFIG if name in base_positions}
    if not positions:
        return False, "没有可保存的基准数据"
    key = "base_manual_history" if persistent else "base_history"
    history = [item for item in GRIP_DATA.get(key, []) if isinstance(item, dict)]
    if not persistent:
        history = history[-(BASE_HISTORY_LIMIT - 1):]
    history.append({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "positions": positions,
    })
    GRIP_DATA[key] = history if persistent else history[-BASE_HISTORY_LIMIT:]
    if not save_grip_data():
        return False, "基准快照写入配置失败"
    return True, history[-1]

def restore_base_history(index=-1):
    history = GRIP_DATA.get("base_history", [])
    if not history:
        return False, "没有可恢复的基准历史"
    try:
        item = history[index]
    except (IndexError, TypeError):
        return False, "基准历史序号无效"
    positions = item.get("positions", {}) if isinstance(item, dict) else {}
    if not isinstance(positions, dict) or not positions:
        return False, "该基准历史无效"
    restored = {name: int(positions[name]) for name in SERVO_CONFIG if name in positions}
    if not restored:
        return False, "该基准历史没有有效舵机数据"
    base_positions.update(restored)
    print(f"✅ 已恢复基准：{item.get('time', '')} | {item.get('source', 'manual')}")
    for name, value in restored.items():
        print(f"  {name:<12} {value}步")
    return True, restored


def restore_manual_base_history(index=-1):
    """恢复一条永久保存的全手指基准快照。"""
    history = GRIP_DATA.get("base_manual_history", [])
    if not history:
        return False, "没有手动保存的基准"
    try:
        item = history[index]
    except (IndexError, TypeError):
        return False, "手动基准序号无效"
    positions = item.get("positions", {}) if isinstance(item, dict) else {}
    restored = {name: int(positions[name]) for name in SERVO_CONFIG if name in positions}
    if not restored:
        return False, "该手动基准没有有效舵机数据"
    base_positions.update(restored)
    print(f"✅ 已恢复手动基准：{item.get('time', '')}")
    return True, restored

def delete_base_history_snapshot(kind="manual", index=-1):
    """删除一条基准历史。kind 取 "auto"（自动快照）或 "manual"（手动快照）。

    手动快照是用户显式保存的，删不删由调用方先向用户确认（GUI 弹窗 / CLI 输入）。
    写盘失败时把内存改回去，避免界面显示已删、磁盘却还留着，下次启动又冒出来。
    返回 (是否成功, 被删的那条或失败说明)。
    """
    key = "base_manual_history" if kind == "manual" else "base_history"
    original = GRIP_DATA.get(key, [])
    if not original:
        return False, "没有可删除的基准历史"
    history = list(original)
    try:
        removed = history[index]
    except (IndexError, TypeError):
        return False, "基准历史序号无效"
    del history[index]
    GRIP_DATA[key] = history
    if not save_grip_data():
        GRIP_DATA[key] = original
        return False, "基准历史删除后写入配置失败"
    return True, removed

def set_servo_base(name, value, source="基准修正"):
    """唯一允许改写单个舵机基准的入口：校验范围 + 留快照 + 在 SERVO_LOCK 内改。

    直接写 base_positions 会绕过 ±POSITION_LIMIT 校验和快照，改错之后所有后续动作
    都跑在错误零点上且没有回退路径，所以 GUI 与其它路径都必须走这里。
    返回 (是否成功, 说明文字)。
    """
    if name not in SERVO_CONFIG:
        return False, f"无效舵机：{name}"
    try:
        new_base = int(value)
    except (TypeError, ValueError):
        return False, "基准必须是整数"

    with SERVO_LOCK:
        if name not in base_positions:
            return False, f"{name} 没有基准数据"
        try:
            old_base = int(base_positions[name])
        except (TypeError, ValueError):
            return False, f"{name} 当前基准不是整数，拒绝覆盖"
        if not -POSITION_LIMIT <= new_base <= POSITION_LIMIT:
            return False, f"基准必须在 ±{POSITION_LIMIT} 步内"
        if old_base == new_base:
            return True, f"{name} 基准已经是 {new_base} 步，未改动"
        # 先留快照再改：改错了还能从基准历史的自动记录里退回来。
        saved, snapshot = save_base_history_snapshot(source)
        if not saved:
            return False, f"改基准前保存快照失败：{snapshot}"
        base_positions[name] = new_base

    print(f"✅ {name} 基准 {old_base} → {new_base} 步（改基准不驱动舵机）")
    return True, f"{name} 基准已从 {old_base} 改为 {new_base} 步"


def restore_servo_base(name, source="恢复启动基准"):
    """把单个舵机基准恢复成本次启动时记录的值；同样走校验与快照。"""
    if name not in SERVO_CONFIG:
        return False, f"无效舵机：{name}"
    startup_value = startup_base_positions.get(name)
    if startup_value is None:
        return False, f"没有 {name} 的本次启动自动基准"
    return set_servo_base(name, startup_value, source)


def set_current_as_servo_base(name, save_history=True):
    if name not in SERVO_CONFIG:
        return False, f"无效舵机：{name}"
    current = read_all_servo_pos().get(name)
    if current is None:
        return False, f"{name} 当前位置读取失败"
    if not save_history:
        # 不存快照是显式请求，但仍要走同一个入口，免得连范围校验也一起跳过。
        with SERVO_LOCK:
            base_positions[name] = int(current)
        print(f"✅ {name} 基准已设为当前位置 {current} 步")
        return True, current
    ok, message = set_servo_base(name, current, "当前锚点基准")
    if not ok:
        return False, message
    return True, current

# ===================== 舵机运动控制 =====================
def build_sync_write_packet(target_pos, speed):
    """组一条 HLS 同步写包体（7 字节：加速度 + 目标位置 + 力矩 + 速度）。

    move_servos / move_to_absolute_positions / send_reset 三个路径以前各抄一份，
    改一处漏两处。这里统一出口，字节序只写一次。
    """
    pos_hls = packetHandler.scs_toscs(target_pos, 15)
    return [
        SERVO_ACCEL,
        packetHandler.scs_lobyte(pos_hls),
        packetHandler.scs_hibyte(pos_hls),
        packetHandler.scs_lobyte(SERVO_TORQUE),
        packetHandler.scs_hibyte(SERVO_TORQUE),
        speed & 0xFF,
        (speed >> 8) & 0xFF,
    ]


def move_to_absolute_positions(target_dict, speed=None, wait_for_settle=False, *, can_send=None):
    """直接驱动到绝对步数，用于基准调试，不经过当前内存基准换算。"""
    if not portHandler or not portHandler.is_open:
        return False, "串口未连接"
    if not target_dict:
        return False, "没有目标位置"
    effective_speed = resolve_speed(speed, "single")
    # 一次同步读拿到全部起点；原来在循环里逐舵机读，N 个目标就 N+1 笔总线往还，
    # 还把“读位置”到“发目标”之间的间隔拉得长短不一。
    start_positions = read_all_servo_pos()
    # Project16 local patch: incomplete feedback must fail closed, even when
    # the adapter's immediately preceding read was successful.
    if set(start_positions) != set(SERVO_CONFIG):
        return False, "反馈未读齐，拒绝发送位置目标"
    clean_targets = {}
    for name, target in target_dict.items():
        if name not in SERVO_CONFIG:
            return False, f"无效舵机：{name}"
        target = int(max(min(int(target), POSITION_LIMIT), -POSITION_LIMIT))
        current = start_positions.get(name)
        if current is not None:
            offset = target - current
            minimum, maximum, calibrated = get_offset_limit(name)
            # 未标定的舵机同样要吃 UNSAFE_GUARD_OFFSET 保护，和 move_servos 一致；
            # 以前只在 calibrated 为真时校验，等于越没标定越没保护。
            if offset < minimum or offset > maximum:
                label = "已标定范围" if calibrated else "未标定保护范围"
                return False, (f"{name}: 相对当前位置偏移 {offset:+} 超出{label} "
                               f"[{minimum:+}, {maximum:+}]")
        clean_targets[name] = target
    try:
        groupSyncWrite.clearParam()
        deltas = []
        for name, target in clean_targets.items():
            servo_id = SERVO_CONFIG[name]
            txpacket = build_sync_write_packet(target, effective_speed)
            if not groupSyncWrite.addParam(servo_id, txpacket):
                # 与 move_servos / send_reset 一致：组包失败就清空参数整批取消。
                groupSyncWrite.clearParam()
                return False, f"{name} 同步写参数添加失败"
            if name in start_positions:
                deltas.append(abs(target - start_positions[name]))
        # Project16 local patch: re-check after every read and packet assembly.
        # None detail means cancelled normally; no position packet was started.
        if can_send is not None and not can_send():
            groupSyncWrite.clearParam()
            return True, None
        comm = groupSyncWrite.txPacket()
        if comm != COMM_SUCCESS:
            return False, packetHandler.getTxRxResult(comm)
        detail = " ".join(f"{name}={target}" for name, target in clean_targets.items())
        print("✅ 已发送绝对位置：" + detail)
        if wait_for_settle:
            max_delta = max(deltas, default=0)
            time.sleep(max(0.15, max_delta / (effective_speed * 50) + 0.1))
        return True, clean_targets
    except Exception as exc:
        return False, f"绝对位置控制失败：{exc}"

def move_servos(delta_dict, speed=None):
    """
    同步控制多个舵机运动指定变化量。
    delta_dict: {舵机名称: 相对上电基准的变化量}
    """
    if not portHandler or not portHandler.is_open:
        print("❌ 串口未连接")
        return False
    if not delta_dict:
        print("❌ 无有效目标位置")
        return False
    # 多舵机同步走更慢的 sync 速度；两者都是调试台可调的运行时值。
    speed_kind = "sync" if len(delta_dict) > 1 else "single"
    effective_speed = resolve_speed(speed, speed_kind)

    invalid_targets = []
    target_pos_dict = {}

    for name, delta in delta_dict.items():
        if name not in SERVO_CONFIG or name not in base_positions:
            invalid_targets.append(f"{name}: 无效舵机或缺少基准")
            continue
        delta = int(delta)
        allowed, reason = check_offset_limit(name, delta)
        if not allowed:
            invalid_targets.append(reason)
            continue
        target_pos_dict[name] = base_positions[name] + delta

    if invalid_targets:
        print("❌ 整批拒绝控制，任一目标超范围或无效都不会发送：")
        for reason in invalid_targets:
            print(f"  - {reason}")
        return False

    if not target_pos_dict:
        print("❌ 没有可控制的有效舵机")
        return False

    groupSyncWrite.clearParam()
    start_positions = read_all_servo_pos()

    print("\n🎯 目标变化量 → 绝对位置：")
    for name, target_pos in list(target_pos_dict.items()):
        servo_id = SERVO_CONFIG[name]
        delta = delta_dict[name]
        # 限幅结果写回 target_pos_dict：只截断局部变量的话，下发的是截断值，
        # 而下面的等待时长和稳定判定用的还是截断前的值。
        # 实测锚点都在 ±3300 以内（触发限幅需要 |base| > 11000），所以这是防御性
        # 一致而非现网 bug；但真触发时它会和下面的“超时返回 False”叠成假失败。
        clamped = int(max(min(target_pos, POSITION_LIMIT), -POSITION_LIMIT))
        if clamped != target_pos:
            print(f"  ⚠️  {name} 目标 {target_pos} 步超出 ±{POSITION_LIMIT}，已按限幅值 {clamped} 步下发")
        target_pos = clamped
        target_pos_dict[name] = target_pos
        print(f"  {name:<12} (ID{servo_id:>2}) {delta:+}步 → {target_pos}步")

        txpacket = build_sync_write_packet(target_pos, effective_speed)

        if not groupSyncWrite.addParam(servo_id, txpacket):
            # 与 send_reset / move_to_absolute_positions 一致：
            # 任一舵机加入失败就整批取消，避免只动部分手指。
            groupSyncWrite.clearParam()
            print(f"❌ 舵机{servo_id}({name}) 加入同步写失败，已取消整批发送")
            return False

    comm_result = groupSyncWrite.txPacket()
    if comm_result == COMM_SUCCESS:
        print("\n✅ 同步指令发送成功")
        deltas = []
        for name, target_pos in target_pos_dict.items():
            if name in start_positions:
                deltas.append(abs(target_pos - start_positions[name]))
        max_delta = max(deltas) if deltas else 1000
        wait_time = (max_delta / (effective_speed * 50)) + 0.1
        print(f"⏳ 等待运动到位（约{wait_time:.2f}秒）...")
        time.sleep(wait_time)

        settle_start = time.perf_counter()
        stable_since = None
        settle_timeout = max(2.0, wait_time * 2.0 + 1.5)
        settled = False
        last_positions = {}
        while time.perf_counter() - settle_start < settle_timeout:
            last_positions = read_all_servo_pos()
            unstable = [
                name for name, target_pos in target_pos_dict.items()
                if name not in last_positions
                or abs(last_positions[name] - target_pos) > SETTLE_POSITION_TOLERANCE
            ]

            if not unstable:
                if stable_since is None:
                    stable_since = time.perf_counter()
                if time.perf_counter() - stable_since >= STABILIZE_TIME:
                    settled = True
                    break
            else:
                stable_since = None
            time.sleep(SETTLE_POLL_INTERVAL)

        if not settled:
            # 超时以前只打印警告就 return True，而 GUI 把「非 False」一律当成功，
            # 于是舵机没到位时界面照样显示“完成”。这里必须如实返回失败。
            missed = " ".join(
                f"{name}={last_positions.get(name, '读取失败')}(目标{target_pos})"
                for name, target_pos in target_pos_dict.items()
            )
            print(f"❌ 稳定确认超时（{settle_timeout:.1f}秒），未确认到位：{missed}")
            print("   指令已下发，舵机可能仍在运动或未达标；请先看实际位置，再决定是否重发。")
            return False

        print("✅ 运动完成！")
        return True
    else:
        print(f"❌ 指令发送失败：{packetHandler.getTxRxResult(comm_result)}")
        return False

def change_servo_base():
    """手动修正单个舵机的基准位置，不立即驱动舵机。"""
    if not base_positions:
        print("❌ 无基准位置数据，无法修改")
        return

    print("\n🧭 当前基准/位置：")
    current_positions = read_all_servo_pos()
    for name in SERVO_CONFIG:
        if name not in base_positions:
            print(f"  {name:<12} 基准读取失败")
            continue
        current_pos = current_positions.get(name, "读取失败")
        current_offset = "读取失败" if current_pos == "读取失败" else f"{current_pos - base_positions[name]:+}"
        print(f"  {name:<12} 基准={base_positions[name]}步 | 当前={current_pos}步 | 相对基准={current_offset}")

    print("\n1. 输入漂移前的绝对步数作为新基准")
    print("2. 恢复该舵机本次启动自动基准")
    print("0. 取消")
    mode = input("请选择：").strip()

    if mode == '0':
        print("已取消。")
        return

    if mode not in ('1', '2'):
        print("❌ 无效选择")
        return

    print("\n💡 可用舵机：", ", ".join(SERVO_CONFIG.keys()))
    servo_name = input("请输入舵机名称：").strip().lower()
    if servo_name not in SERVO_CONFIG or servo_name not in base_positions:
        print("❌ 无效舵机或该舵机无基准数据")
        return

    old_base = base_positions[servo_name]

    if mode == '2':
        if servo_name not in startup_base_positions:
            print("❌ 没有本次启动的自动基准可恢复")
            return
        new_base = startup_base_positions[servo_name]
    else:
        try:
            new_base = int(input("请输入漂移前的绝对步数：").strip())
        except ValueError:
            print("❌ 请输入整数")
            return
        if not -POSITION_LIMIT <= new_base <= POSITION_LIMIT:
            print(f"❌ 基准必须在 ±{POSITION_LIMIT} 步内")
            return

    current_pos = current_positions.get(servo_name)
    if current_pos is not None:
        print(f"当前实际位置：{current_pos} 步 | 相对新基准：{current_pos - new_base:+} 步")

    confirm = input(f"确认把 {servo_name} 基准从 {old_base} 改为 {new_base}？(y/N)：").strip().lower()
    if confirm != 'y':
        print("已取消。")
        return

    base_positions[servo_name] = new_base
    print(f"✅ {servo_name} 基准已改为 {new_base} 步")
    print("ℹ️  修改基准不会立即驱动舵机；下一次控制或复位时才按新基准计算。")

def read_feedback(name):
    """读取绝对位置和运动状态；通信失败或舵机错误都视为不可验收。"""
    servo_id = SERVO_CONFIG.get(name)
    if servo_id is None:
        return None, None

    raw, comm, error = packetHandler.read2ByteTxRx(servo_id, HLS_PRESENT_POSITION_L)
    if comm != COMM_SUCCESS:
        print(f"  ❌ {name} (ID{servo_id}) 读取位置失败：{packetHandler.getTxRxResult(comm)}")
        return None, None
    if error:
        print(f"  ⚠️  {name} (ID{servo_id}) 返回舵机错误：错误码 {error}")
        return None, None

    moving_raw, comm, error = packetHandler.read1ByteTxRx(servo_id, HLS_MOVING)
    if comm != COMM_SUCCESS:
        print(f"  ❌ {name} (ID{servo_id}) 读取运动状态失败：{packetHandler.getTxRxResult(comm)}")
        return None, None
    if error:
        print(f"  ⚠️  {name} (ID{servo_id}) 返回舵机错误：错误码 {error}")
        return None, None

    position = packetHandler.scs_tohost(raw, 15)
    moving = packetHandler.scs_tohost(moving_raw, 1)
    return position, moving


def send_reset(targets, *, speed=None, can_send=None):
    """一次同步发送复位目标；任一舵机加入失败都取消整包。"""
    # 与其余运动路径统一走 accessor：直接 MOTION_SPEEDS["reset"] 一旦 key 缺失
    # 就是 KeyError，而 get_motion_speed 有兜底默认值。
    reset_speed = resolve_speed(speed, "reset")
    groupSyncWrite.clearParam()
    try:
        for name, target_pos in targets.items():
            servo_id = SERVO_CONFIG[name]
            txpacket = build_sync_write_packet(target_pos, reset_speed)
            if not groupSyncWrite.addParam(servo_id, txpacket):
                print(f"  ⚠️  {name} (ID{servo_id}) 加入同步复位失败")
                return False

        print(f"  📡 同步发送 {len(targets)} 个舵机复位目标...")
        if can_send is not None and not can_send():
            return None
        comm_result = groupSyncWrite.txPacket()
        if comm_result != COMM_SUCCESS:
            print(f"  ❌ 同步复位指令失败：{packetHandler.getTxRxResult(comm_result)}")
            return False

        print(f"  ✅ 已同步发送 {len(targets)} 个舵机")
        return True
    finally:
        groupSyncWrite.clearParam()


# ===================== 软件急停（关闭力矩） =====================
# 这是 12.6#7 补上的应急路径：之前全代码只能写 goal torque，现场出事只能断电。
# 关力矩后手指会立刻失去保持力（被绳子/结构弹回），属于应急手段，不是常规停机；
# 恢复现场必须重新调临界锚点。急停优先于总线整洁：后台任务持锁时也允许直接发，
# 代价是可能与在途报文冲突，所以每舵机重试几次，失败会在结果里如实报告。

def torque_off_servo(name, retries=3):
    """关闭单个舵机力矩，返回 (成功, 说明)。"""
    if packetHandler is None:
        return False, "串口未连接"
    servo_id = SERVO_CONFIG[name]
    last_comm = None
    for _ in range(max(1, retries)):
        comm, _error = packetHandler.write1ByteTxRx(servo_id, HLS_TORQUE_ENABLE, 0)
        last_comm = comm
        if comm == COMM_SUCCESS:
            return True, "力矩已关闭"
        time.sleep(0.02)
    return False, f"写入失败（comm={last_comm}，已重试）"


def emergency_stop_torque_off(retries=3):
    """急停：逐个关闭全部舵机力矩。返回 {name: (成功, 说明)}。"""
    results = {}
    for name in SERVO_CONFIG:
        results[name] = torque_off_servo(name, retries=retries)
    return results


def wait_for_reset(targets):
    """验收位置并等待舵机停止；返回 (是否稳定, 异常名列表, 仍在运动名单, 是否允许补发)。"""
    deadline = time.monotonic() + RESET_TIMEOUT
    stable_since = None
    moving_names = []
    mismatch_names = []

    while time.monotonic() < deadline:
        moving_names.clear()
        mismatch_names.clear()

        for name, target_pos in targets.items():
            position, moving = read_feedback(name)
            if position is None:
                return False, [name], [], False
            if abs(position - target_pos) > SETTLE_POSITION_TOLERANCE:
                mismatch_names.append(name)
            if moving:
                moving_names.append(name)

        if moving_names:
            stable_since = None
            time.sleep(SETTLE_POLL_INTERVAL)
            continue

        if not mismatch_names:
            if stable_since is None:
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= STABILIZE_TIME:
                return True, [], [], True
        else:
            stable_since = None

        time.sleep(SETTLE_POLL_INTERVAL)

    return False, list(dict.fromkeys(mismatch_names + moving_names)), list(moving_names), not moving_names


def reset_all_servos():
    """全局复位：同步发送后按反馈验收，只对漏动作舵机补发。"""
    if not base_positions:
        print("❌ 无基准位置数据，无法复位")
        return False

    targets = {}
    invalid = []
    for name in SERVO_CONFIG:
        if name not in base_positions:
            invalid.append(f"{name}: 缺少基准")
            continue
        raw_base = base_positions[name]
        servo_id = SERVO_CONFIG.get(name)
        if servo_id is None:
            invalid.append(f"{name}: 无效舵机")
            continue
        try:
            base_pos = int(raw_base)
        except (TypeError, ValueError):
            invalid.append(f"{name}: 基准不是有效整数")
            continue
        if base_pos < -POSITION_LIMIT or base_pos > POSITION_LIMIT:
            invalid.append(f"{name}: 基准 {base_pos} 超出 ±{POSITION_LIMIT}")
            continue
        targets[name] = base_pos

    if invalid:
        print("❌ 以下舵机基准无效，取消整批复位：")
        for reason in invalid:
            print(f"  - {reason}")
        return False

    if not targets:
        print("❌ 无有效舵机，无法复位")
        return False

    print("\n🔄 执行全局复位，回到上电基准位置...")

    # 复位前先确认能读到有效反馈，避免把通信失败误当成已到位。
    for name in targets:
        position, _ = read_feedback(name)
        if position is None:
            print(f"❌ {name} 复位前反馈异常，已取消复位")
            return False

    if CALIBRATION_STOP_EVENT.is_set():
        print("⏹️  已按停止请求取消本次复位。")
        return False

    if not send_reset(targets):
        return False
    for attempt in range(RESET_RETRY_COUNT + 1):
        # 停止任务现在能真正中断复位：只拦“补发”，已经在途的舵机指令撤不回来。
        if CALIBRATION_STOP_EVENT.is_set():
            print("⏹️  已按停止请求中断复位流程，不再补发。")
            return False
        settled, failed, moving, can_retry = wait_for_reset(targets)
        if settled:
            print("✅ 全部舵机已回到基准并稳定")
            return True

        if moving:
            print(f"⚠️  复位超时，以下舵机仍在运动：{', '.join(moving)}")
            print("已停止自动补发，请观察后手动处理。")
            return False

        if not can_retry:
            print("⚠️  复位反馈异常，已停止自动补发")
            return False

        if not failed:
            print("⚠️  复位验收超时，已停止自动补发")
            return False

        if attempt >= RESET_RETRY_COUNT:
            break

        # 等待期间用户按了停止，就不要再补发任何目标。
        if CALIBRATION_STOP_EVENT.is_set():
            print("⏹️  已按停止请求中断复位流程，不再补发。")
            return False

        retry_targets = {name: targets[name] for name in failed}
        print(f"🔁 第 {attempt + 1}/{RESET_RETRY_COUNT} 轮定向补发：{', '.join(retry_targets)}")
        for name in retry_targets:
            if not send_reset({name: retry_targets[name]}):
                return False

    print("⚠️  以下舵机复位未通过验收：")
    for name in failed:
        print(f"  - {name}")
    return False


def show_current_pos():
    print("\n📊 当前舵机位置：")
    current = read_all_servo_pos()
    for name in SERVO_CONFIG:
        pos = current.get(name, "读取失败")
        if pos == "读取失败" or name not in base_positions:
            offset = "读取失败"
        else:
            offset = f"{pos - base_positions[name]:+}"
        print(f"  {name:<12} (ID{SERVO_CONFIG[name]:>2}) = {pos}步 | 相对基准 {offset}")
    return current


# ===================== 参数与漂移诊断 =====================
def read_value(servo_id, address, length):
    if length == 1:
        value, comm, _ = packetHandler.read1ByteTxRx(servo_id, address)
    else:
        value, comm, _ = packetHandler.read2ByteTxRx(servo_id, address)
    return (value, comm) if comm == COMM_SUCCESS else (None, comm)

def format_value(value):
    return "-" if value is None else str(value)

def show_servo_params():
    print("\n🔧 开始只读参数检查，不写入、不驱动运动。")
    readable_count = 0

    for name, servo_id in SERVO_CONFIG.items():
        model, comm = read_value(servo_id, HLS_MODEL_L, 2)
        internal_id, _ = read_value(servo_id, HLS_ID, 1)
        baud_code, _ = read_value(servo_id, HLS_BAUD_RATE, 1)
        mode, _ = read_value(servo_id, HLS_MODE, 1)
        torque_enable, _ = read_value(servo_id, HLS_TORQUE_ENABLE, 1)
        min_limit, _ = read_value(servo_id, HLS_MIN_ANGLE_LIMIT_L, 2)
        max_limit, _ = read_value(servo_id, HLS_MAX_ANGLE_LIMIT_L, 2)
        cw_dead, _ = read_value(servo_id, HLS_CW_DEAD, 1)
        ccw_dead, _ = read_value(servo_id, HLS_CCW_DEAD, 1)
        offset_raw, _ = read_value(servo_id, HLS_OFS_L, 2)
        position_raw, _ = read_value(servo_id, HLS_PRESENT_POSITION_L, 2)
        speed_raw, _ = read_value(servo_id, HLS_PRESENT_SPEED_L, 2)
        load_raw, _ = read_value(servo_id, HLS_PRESENT_LOAD_L, 2)
        voltage, _ = read_value(servo_id, HLS_PRESENT_VOLTAGE, 1)
        temperature, _ = read_value(servo_id, HLS_PRESENT_TEMPERATURE, 1)
        moving, _ = read_value(servo_id, HLS_MOVING, 1)
        current_raw, _ = read_value(servo_id, HLS_PRESENT_CURRENT_L, 2)

        print(f"\n--- {name} (ID {servo_id}) ---")
        if model is None:
            print(f"读取失败：{packetHandler.getTxRxResult(comm)}")
        else:
            readable_count += 1
            print(f"模型号原始值       : {model} (0x{model:04X})")

        print(f"内部 ID            : {format_value(internal_id)}")
        print(f"波特率代码         : {format_value(baud_code)} ({BAUD_CODES.get(baud_code, '-')})")
        print(f"模式               : {format_value(mode)}")
        print(f"力矩使能           : {format_value(torque_enable)}")
        print(f"最小/最大限位      : {format_value(min_limit)} / {format_value(max_limit)}")
        print(f"顺/逆时针死区      : {format_value(cw_dead)} / {format_value(ccw_dead)}")
        print(f"零点偏移           : {'-' if offset_raw is None else packetHandler.scs_tohost(offset_raw, 15)}")
        print(f"当前位置           : {'-' if position_raw is None else packetHandler.scs_tohost(position_raw, 15)}")
        print(f"当前速度           : {'-' if speed_raw is None else packetHandler.scs_tohost(speed_raw, 15)}")
        print(f"当前负载           : {'-' if load_raw is None else packetHandler.scs_tohost(load_raw, 15)}")
        print(f"当前电流           : {'-' if current_raw is None else packetHandler.scs_tohost(current_raw, 15)}")
        print(f"电压/温度          : {format_value(voltage)} / {format_value(temperature)}")
        print(f"是否运动           : {format_value(moving)}")

    print(f"\n✅ 只读参数检查完成：{readable_count}/{len(SERVO_CONFIG)} 个舵机可读取。")

def read_middle_status():
    fields = [
        ("middle_position", HLS_PRESENT_POSITION_L, 2, True),
        ("middle_speed", HLS_PRESENT_SPEED_L, 2, True),
        ("middle_load", HLS_PRESENT_LOAD_L, 2, True),
        ("middle_current", HLS_PRESENT_CURRENT_L, 2, True),
        ("middle_voltage", HLS_PRESENT_VOLTAGE, 1, False),
        ("middle_temperature", HLS_PRESENT_TEMPERATURE, 1, False),
    ]
    values = {}
    middle_id = SERVO_CONFIG["middle"]

    for name, address, length, signed in fields:
        value, comm = read_value(middle_id, address, length)
        if value is None:
            values[name] = ""
        elif signed:
            values[name] = packetHandler.scs_tohost(value, 15)
        else:
            values[name] = value
    return values

def read_other_positions():
    result = {}
    group_sync = GroupSyncRead(packetHandler, HLS_PRESENT_POSITION_L, 2)
    for name, servo_id in SERVO_CONFIG.items():
        if name != "middle":
            group_sync.addParam(servo_id)

    comm = group_sync.txRxPacket()
    if comm == COMM_SUCCESS:
        for name, servo_id in SERVO_CONFIG.items():
            if name != "middle" and group_sync.isAvailable(servo_id, HLS_PRESENT_POSITION_L, 2):
                raw = group_sync.getData(servo_id, HLS_PRESENT_POSITION_L, 2)
                result[f"{name}_position"] = packetHandler.scs_tohost(raw, 15)

    group_sync.clearParam()
    return result

def record_middle_drift(max_seconds=0):
    print("\n🧪 开始记录中指漂移。保持姿态和负载不变。")
    print("按 Ctrl+C 停止，日志会自动保存。")
    start_time = time.perf_counter()
    headers = [
        "time", "elapsed_s", "middle_position", "middle_speed", "middle_load",
        "middle_current", "middle_voltage", "middle_temperature",
        "thumb_root_position", "thumb_mid_position", "thumb_tip_position",
        "index_position", "ring_position",
    ]
    # 每次记录存独立文件，不再用 "w" 模式覆盖上一份漂移日志。
    log_path = DIAGNOSTIC_CSV.with_name(
        "middle_drift_log_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".csv")
    sample_count = 0
    last_status_time = 0.0
    last_position_time = 0.0

    try:
        with log_path.open("w", newline="", encoding="utf-8-sig") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=headers)
            writer.writeheader()

            while max_seconds <= 0 or time.perf_counter() - start_time < max_seconds:
                if CALIBRATION_STOP_EVENT.is_set():
                    break
                now = time.perf_counter()
                row = None

                if now - last_status_time >= MIDDLE_STATUS_INTERVAL:
                    row = {
                        "time": datetime.now().isoformat(timespec="milliseconds"),
                        "elapsed_s": f"{now:.3f}",
                    }
                    row.update(read_middle_status())
                    last_status_time = now

                if now - last_position_time >= MIDDLE_POSITION_INTERVAL:
                    if row is None:
                        row = {
                            "time": datetime.now().isoformat(timespec="milliseconds"),
                            "elapsed_s": f"{now:.3f}",
                        }
                    row.update(read_other_positions())
                    last_position_time = now

                if row is not None:
                    for key in headers:
                        row.setdefault(key, "")
                    writer.writerow(row)
                    csv_file.flush()
                    sample_count += 1
                    print(f"\r已记录 {sample_count} 行 | middle={row.get('middle_position', '')}", end="", flush=True)

                time.sleep(0.02)

    except KeyboardInterrupt:
        print("\n\n已停止记录。")
    finally:
        print(f"📄 日志已保存：{log_path}")

# ===================== 抓取临界标定 =====================
GRIP_TEST_FINGERS = ["index", "middle", "ring"]
GRIP_STEP_SIZE = 200
GRIP_STEP_DELAY = 0.8
GRIP_DEFAULT_SETTLE_TIME = 3.0
GRIP_DEFAULT_MARGIN = 0.08

GRIP_DATA = {
    "thumb_deltas": {"thumb_root": 0, "thumb_mid": 0, "thumb_tip": 0},
    "finger_directions": {"index": 1, "middle": 1, "ring": 1},
    "finger_critical": {},
    "finger_safe": {},
    "finger_margin": GRIP_DEFAULT_MARGIN,
    "thumb_settle": GRIP_DEFAULT_SETTLE_TIME,
    "step_size": GRIP_STEP_SIZE,
    "current_start_max_steps": 8000,
    "max_steps": 16000,
    "grip_sequence": [],
    "sequence_presets": {},
    "base_history": [],
    # 手动基准快照必须在这里登记；否则 load_grip_data 不会读它，
    # 而下一次整份回写会把磁盘上的手动基准直接删掉。
    "base_manual_history": [],
    # 调试台调过的运动速度同样要登记，重启后才能接着用。
    "motion_speeds": {},
}

def load_grip_data():
    try:
        with GRIP_CONFIG_FILE.open('r', encoding='utf-8') as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            print("⚠️  抓取标定数据格式异常，将使用默认参数")
            return
        for key in GRIP_DATA:
            if key in saved:
                GRIP_DATA[key] = saved[key]
        # 默认表里还没登记的历史字段也要保留并登记，
        # 否则下一次 save_grip_data 整份回写会静默删掉实机数据。
        for key, value in saved.items():
            if key not in GRIP_DATA:
                GRIP_DATA[key] = value
                print(f"⚠️  配置含未登记字段 {key}，已保留并登记")
        if not isinstance(GRIP_DATA.get("sequence_presets"), dict):
            GRIP_DATA["sequence_presets"] = {}
        print(f"✅ 已加载抓取标定数据：{GRIP_CONFIG_FILE.name}")
    except FileNotFoundError:
        print("ℹ️  未找到抓取标定数据，将使用默认参数")
    except Exception as e:
        print(f"⚠️  加载抓取标定数据失败：{e}")

def save_grip_data():
    """临时文件 + 原子替换保存，并留下上一份 .bak，避免写一半损坏标定数据。"""
    temp_file = GRIP_CONFIG_FILE.with_name(GRIP_CONFIG_FILE.name + ".tmp")
    backup_file = GRIP_CONFIG_FILE.with_name(GRIP_CONFIG_FILE.name + ".bak")
    try:
        with temp_file.open('w', encoding='utf-8') as f:
            json.dump(GRIP_DATA, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        if GRIP_CONFIG_FILE.exists():
            shutil.copy2(GRIP_CONFIG_FILE, backup_file)
        os.replace(temp_file, GRIP_CONFIG_FILE)
        print("💾 抓取标定数据已保存")
        return True
    except Exception as e:
        print(f"❌ 保存抓取标定数据失败：{e}")
        return False
    finally:
        # 失败时不留临时文件；成功时 os.replace 已经把它换走。
        try:
            if temp_file.exists():
                temp_file.unlink()
        except OSError:
            pass

load_grip_data()
# 配置只负责保存速度，能不能用由 apply_saved_motion_speeds 按上限裁决。
apply_saved_motion_speeds()

def read_servo_status(name):
    servo_id = SERVO_CONFIG[name]
    position, _ = read_value(servo_id, HLS_PRESENT_POSITION_L, 2)
    load, _ = read_value(servo_id, HLS_PRESENT_LOAD_L, 2)
    current, _ = read_value(servo_id, HLS_PRESENT_CURRENT_L, 2)
    temperature, _ = read_value(servo_id, HLS_PRESENT_TEMPERATURE, 1)
    voltage, _ = read_value(servo_id, HLS_PRESENT_VOLTAGE, 1)

    return {
        "position": packetHandler.scs_tohost(position, 15) if position is not None else None,
        "load": packetHandler.scs_tohost(load, 15) if load is not None else None,
        "current": packetHandler.scs_tohost(current, 15) if current is not None else None,
        "temperature": temperature,
        "voltage": voltage,
    }

def prompt_int(label, default):
    raw = input(f"{label} [默认 {default}]：").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"⚠️  输入无效，使用默认 {default}")
        return default

def prompt_float(label, default, minimum=0.0, maximum=3600.0):
    raw = input(f"{label} [默认 {default}]：").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        if minimum <= value <= maximum:
            return value
        print(f"⚠️  请输入 {minimum}~{maximum}，使用默认 {default}")
        return default
    except ValueError:
        print(f"⚠️  输入无效，使用默认 {default}")
        return default

def prompt_direction(name, default):
    text = "+" if default >= 0 else "-"
    raw = input(f"{name} 收紧方向 [默认 {text}]：").strip()
    if raw in ("+", "-"):
        return 1 if raw == "+" else -1
    return default

def prompt_thumb_deltas():
    print("\n🦍 大拇指相对基准变化量（这些值可修改，默认用上次保存值）")
    for name in ("thumb_root", "thumb_mid", "thumb_tip"):
        old = GRIP_DATA["thumb_deltas"].get(name, 0)
        GRIP_DATA["thumb_deltas"][name] = prompt_int(f"  {name}", old)

def prompt_test_params(selected_fingers=GRIP_TEST_FINGERS, current_mode=False):
    if not current_mode:
        GRIP_DATA["thumb_settle"] = prompt_float(
            "大拇指到位后停留秒数",
            GRIP_DATA["thumb_settle"],
            0.0,
            60.0,
        )

    for name in selected_fingers:
        GRIP_DATA["finger_directions"][name] = prompt_direction(
            name,
            GRIP_DATA["finger_directions"].get(name, 1),
        )

    GRIP_DATA["step_size"] = prompt_int(
        "每次增加步数",
        GRIP_DATA.get("step_size", GRIP_STEP_SIZE),
    )
    GRIP_DATA["step_size"] = max(50, min(2000, GRIP_DATA["step_size"]))

    max_label = (
        "从当前位置最多继续增加步数"
        if current_mode
        else "每根手指最大测试步数"
    )
    default_max = (
        GRIP_DATA.get("current_start_max_steps", 8000)
        if current_mode
        else GRIP_DATA["max_steps"]
    )
    GRIP_DATA["max_steps"] = prompt_int(max_label, default_max)
    effective_limit = POSITION_LIMIT
    if selected_fingers:
        per_finger_limits = [
            get_offset_limit(name)[1] for name in selected_fingers
        ]
        effective_limit = min(per_finger_limits)
    GRIP_DATA["max_steps"] = max(
        GRIP_DATA["step_size"],
        min(effective_limit, GRIP_DATA["max_steps"]),
    )
    if effective_limit < POSITION_LIMIT:
        print(
            f"ℹ️  已按所选舵机安全范围限制本次最大测试步数：{effective_limit}"
        )
    if current_mode:
        GRIP_DATA["current_start_max_steps"] = GRIP_DATA["max_steps"]

    GRIP_DATA["finger_margin"] = prompt_float(
        "接近临界前的回退比例（0~0.3）",
        GRIP_DATA["finger_margin"],
        0.0,
        0.3,
    )

def move_and_measure(delta_dict, wait_seconds=None):
    before_status = {}
    for name in delta_dict:
        before_status[name] = read_servo_status(name)

    move_servos(delta_dict)
    time.sleep(GRIP_STEP_DELAY if wait_seconds is None else wait_seconds)

    after_status = {}
    for name in delta_dict:
        after_status[name] = read_servo_status(name)

    return before_status, after_status

def detect_rebound(name, target_delta, before, after):
    """
    临界判断依据：
    1. 目标位置和实际位置的追踪误差突然增大；
    2. 负载或电流相比上一步发生明显突变。
    由于 HLS3612M 的负载/电流标定单位还需实测确认，这里用相对变化判断。
    """
    if before["position"] is None or after["position"] is None:
        return True, "位置读取失败", None

    actual_delta = after["position"] - base_positions[name]
    tracking_error = abs(actual_delta - target_delta)
    tracking_hit = tracking_error > max(400, abs(target_delta) * 0.18)

    load_jump = False
    current_jump = False
    if before["load"] is not None and after["load"] is not None:
        load_jump = abs(after["load"] - before["load"]) >= 150
    if before["current"] is not None and after["current"] is not None:
        current_jump = abs(after["current"] - before["current"]) >= 100

    reasons = []
    if tracking_hit:
        reasons.append(f"追踪误差{tracking_error}步")
    if load_jump:
        reasons.append(f"负载变化{after['load'] - before['load']:+}")
    if current_jump:
        reasons.append(f"电流变化{after['current'] - before['current']:+}")

    rebound = tracking_hit or load_jump or current_jump
    return rebound, "; ".join(reasons), actual_delta

def append_grip_log(row):
    file_exists = GRIP_LOG_FILE.exists()
    headers = [
        "time", "finger", "target_delta", "actual_delta", "tracking_error",
        "load", "current", "temperature", "rebound", "reason",
    ]
    with GRIP_LOG_FILE.open("a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)

def calibrate_finger_critical(name, direction, start_delta=None, return_to_base=True):
    print(f"\n--- 标定 {name} | 收紧方向 {direction:+} ---")
    print("请确保测试对象已经放好。按 Ctrl+C 可中止当前标定。")

    if start_delta is None:
        print("↩️  先回到上电基准 0")
        move_and_measure({name: 0})
        start_delta = 0
    else:
        print(f"📍 以当前位置 {start_delta:+} 为测试起点，不额外移动")

    last_stable_delta = int(start_delta)
    critical_delta = None
    step_size = int(GRIP_DATA.get("step_size", GRIP_STEP_SIZE))

    for raw_step in range(step_size, GRIP_DATA["max_steps"] + 1, step_size):
        if CALIBRATION_STOP_EVENT.is_set():
            break
        target_delta = start_delta + direction * raw_step
        minimum, maximum, calibrated = get_offset_limit(name)
        hard_limit = maximum if direction > 0 else -minimum
        calibrated_label = "已标定" if calibrated else "未标定保护"
        if abs(target_delta) > hard_limit:
            print(
                f"⚠️  目标达到 {name} {calibrated_label}范围 "
                f"{minimum:+}~{maximum:+}，停止测试"
            )
            break

        before, after = move_and_measure({name: target_delta}, wait_seconds=GRIP_STEP_DELAY)
        rebound, reason, actual_delta = detect_rebound(name, target_delta, before, after)

        tracking_error = None
        if actual_delta is not None:
            tracking_error = abs(actual_delta - target_delta)

        print(
            f"  +{raw_step:>5}步 | 目标 {target_delta:+} | 实际偏移 "
            f"{format_value(actual_delta)} | 误差 {format_value(tracking_error)} | "
            f"负载 {format_value(after['load'])} | 电流 {format_value(after['current'])} | "
            f"{'疑似临界' if rebound else '稳定'}"
        )

        append_grip_log({
            "time": datetime.now().isoformat(timespec="seconds"),
            "finger": name,
            "target_delta": target_delta,
            "actual_delta": actual_delta,
            "tracking_error": tracking_error,
            "load": after["load"],
            "current": after["current"],
            "temperature": after["temperature"],
            "rebound": int(rebound),
            "reason": reason,
        })

        if rebound:
            critical_delta = last_stable_delta
            print(f"⚠️  检测到疑似泄力/回弹：{reason}")
            break

        last_stable_delta = target_delta

    if critical_delta is None:
        if last_stable_delta == start_delta:
            print(f"❌ {name} 未得到有效临界点，请检查通信或增大测试范围")
            return False
        critical_delta = last_stable_delta
        print(f"⚠️  {name} 到达最大测试步数仍未触发判据，使用最后稳定值")

    margin_ratio = float(GRIP_DATA["finger_margin"])
    safe_delta = int(critical_delta * (1 - margin_ratio))
    GRIP_DATA["finger_critical"][name] = critical_delta
    GRIP_DATA["finger_safe"][name] = safe_delta

    print(f"✅ {name} 临界变化量：{critical_delta:+}步")
    print(f"✅ {name} 保存安全变化量：{safe_delta:+}步（回退 {margin_ratio:.0%}）")

    if return_to_base:
        print("↩️  先回到基准，准备下一根测试")
        move_and_measure({name: 0})
    else:
        print("↩️  回到本次测得的安全变化量")
        move_and_measure({name: safe_delta})
    return True

def calibrate_grip_critical():
    if not base_positions:
        print("❌ 没有上电基准，无法标定")
        return

    print("\n🧰 抓取临界标定")
    print("步骤：先把物体放入手掌，输入大拇指参数并等待，然后逐根自动测试。")
    prompt_thumb_deltas()
    prompt_test_params()

    print("\n1️⃣ 控制大拇指到位")
    move_and_measure(dict(GRIP_DATA["thumb_deltas"]), wait_seconds=GRIP_DATA["thumb_settle"])

    print("\n2️⃣ 逐根测试三指临界")
    for name in GRIP_TEST_FINGERS:
        direction = int(GRIP_DATA["finger_directions"].get(name, 1))
        if not calibrate_finger_critical(name, direction):
            return

    save_grip_data()
    print("\n🎉 抓取临界标定完成：")
    for name in GRIP_TEST_FINGERS:
        critical = GRIP_DATA["finger_critical"].get(name, "-")
        safe = GRIP_DATA["finger_safe"].get(name, "-")
        direction = int(GRIP_DATA["finger_directions"].get(name, 1))
        print(f"  {name:<8} 方向 {direction:+} | 临界 {critical} | 保存安全值 {safe}")

def prompt_finger_selection():
    print("\n🎯 选择要测试的手指")
    print("  1. index")
    print("  2. middle")
    print("  3. ring")
    print("  12. index + middle")
    print("  13. index + ring")
    print("  23. middle + ring")
    print("  0. 全部三根 [默认]")
    raw = input("请输入数字组合：").strip().replace(",", "").replace("，", "").replace(" ", "")
    if raw in ("", "0", "all", "ALL", "全部"):
        return list(GRIP_TEST_FINGERS)
    if raw and all(ch in "123" for ch in raw):
        selected = []
        for ch in raw:
            name = GRIP_TEST_FINGERS[int(ch) - 1]
            if name not in selected:
                selected.append(name)
        return selected
    print("❌ 无效选择，请输入 1/2/3 的组合，或 0 表示全部")
    return []

def calibrate_grip_critical_from_current(fingers=None, save_thumb=False):
    if not base_positions:
        print("❌ 没有上电基准，无法标定")
        return False, "没有上电基准，无法标定"

    # 已知问题：界面传入的 fingers/save_thumb 仍会被下面的终端询问覆盖，
    # 需要实机验证后再改成参数化流程，见 TECHNICAL.md 的未解决项。
    fingers = prompt_finger_selection()
    fingers = fingers or prompt_finger_selection()
    if not fingers:
        return False, "未选择要测试的手指"

    current = read_all_servo_pos()
    missing = [
        name for name in SERVO_CONFIG
        if name not in base_positions or current.get(name) is None
    ]
    if missing:
        print(f"❌ 以下舵机位置或基准读取失败：{', '.join(missing)}")
        return False, "舵机位置或基准读取失败，未开始标定"

    current_deltas = {
        name: current[name] - base_positions[name]
        for name in SERVO_CONFIG
    }

    print("\n📋 当前位置将作为测试起点：")
    for name in fingers:
        print(f"  {name:<8} 相对基准 {current_deltas[name]:+}")
    print(f"  大拇指保持当前位置，不额外驱动。")

    save_thumb = input("是否把当前大拇指位置保存为之后运行用的姿态？(y/N)：").strip().lower()
    save_thumb = "y" if save_thumb else input("是否把当前大拇指位置保存为之后运行用的姿态？(y/N)：").strip().lower()
    if save_thumb == 'y':
        for name in ("thumb_root", "thumb_mid", "thumb_tip"):
            GRIP_DATA["thumb_deltas"][name] = current_deltas[name]
        save_grip_data()

    prompt_test_params(fingers, current_mode=True)

    print("\n2️⃣ 从当前位置开始逐根测试临界")
    for name in fingers:
        direction = int(GRIP_DATA["finger_directions"].get(name, 1))
        start_delta = current_deltas[name]
        if not calibrate_finger_critical(
            name,
            direction,
            start_delta=start_delta,
            return_to_base=False,
        ):
            return False, f"{name} 临界标定未完成"

    if not save_grip_data():
        return False, "标定结果写入配置失败"
    print("\n🎉 当前位置临界标定完成：")
    for name in fingers:
        critical = GRIP_DATA["finger_critical"].get(name, "-")
        safe = GRIP_DATA["finger_safe"].get(name, "-")
        direction = int(GRIP_DATA["finger_directions"].get(name, 1))
        print(f"  {name:<8} 方向 {direction:+} | 临界 {critical} | 保存安全值 {safe}")
    return True, "临界标定完成"

THUMB_NAMES = ("thumb_root", "thumb_mid", "thumb_tip")
FINGER_ALIASES = {
    "i": "index",
    "index": "index",
    "m": "middle",
    "middle": "middle",
    "r": "ring",
    "ring": "ring",
    "tr": "thumb_root",
    "thumb_root": "thumb_root",
    "tm": "thumb_mid",
    "thumb_mid": "thumb_mid",
    "tt": "thumb_tip",
    "thumb_tip": "thumb_tip",
}

def parse_grip_step_names(raw):
    raw = raw.strip().lower()
    if raw in ("thumb", "thumbs", "thumb_all", "大拇指"):
        return list(THUMB_NAMES)

    names = []
    for token in raw.replace("，", "/").replace(",", "/").replace(" ", "/").split("/"):
        token = token.strip()
        if not token:
            continue
        if token not in FINGER_ALIASES:
            return None
        name = FINGER_ALIASES[token]
        if name not in names:
            names.append(name)
    return names

def strip_grip_sequence_done(raw):
    """去掉行尾 done 标记，返回处理后的输入和是否包含 done。"""
    probe = raw.strip().lower()
    if probe in ("done", "finish", "ok", "完成"):
        return "", True

    if probe.endswith(" done") or probe.endswith("/ done"):
        return raw[: -len("done")], True
    if probe.endswith("/done"):
        return raw[: -len("/done")], True
    return raw, False

def parse_grip_sequence_line(raw):
    """解析一行式动作序列。

    每个步骤支持多个舵机同步：
      thumb_mid +2200 thumb_tip +3000 0
    多个步骤用 / 分隔：
      thumb_mid +2200 thumb_tip +3000 0 / thumb_tip +3600 0 done
    步骤末尾的独立数字是整步额外停留秒数；0 表示不额外等待。
    """
    sequence = []
    raw = raw.replace("，", "/").replace(",", "/").replace("；", "/").replace(";", "/")

    for token in raw.split("/"):
        token = token.strip()
        if not token or token.lower() in ("done", "finish", "ok", "完成"):
            continue

        parts = token.split()
        names = []
        deltas = {}
        wait = 0.0
        index = 0

        while index < len(parts):
            name_token = parts[index]
            name = FINGER_ALIASES.get(name_token.lower())
            if name is None:
                if index == len(parts) - 1:
                    try:
                        wait = float(name_token)
                    except ValueError:
                        return None, f"无法识别的内容：{name_token}"
                    if wait != -1 and (wait < 0 or wait > 3600):
                        return None, f"停留秒数必须在 0~3600，或使用 -1 实时询问"
                    break

                return None, f"未知舵机名：{name_token}"

            if index + 1 >= len(parts):
                return None, f"{name} 缺少变化量"

            delta_token = parts[index + 1]
            try:
                delta = int(delta_token)
            except ValueError:
                return None, f"{name} 的变化量不是整数：{delta_token}"

            if name in deltas:
                return None, f"一步内重复控制舵机：{name}"

            names.append(name)
            deltas[name] = delta
            index += 2

        if not names:
            return None, "空的动作步骤"

        sequence.append({"names": names, "deltas": deltas, "wait": wait})

    return sequence, None

def normalize_saved_sequence(sequence):
    """兼容旧格式；无偏移量的步骤从保存姿态取值。"""
    normalized = []
    for step in sequence:
        item = dict(step)
        names = item.get("names", [])
        deltas = dict(item.get("deltas", {}))
        for name in names:
            deltas.setdefault(name, None)
        item["deltas"] = deltas
        normalized.append(item)
    return normalized

def format_grip_sequence_line(sequence):
    sequence = normalize_saved_sequence(sequence)
    if not sequence:
        return "(空序列) done"

    parts = []
    for step in sequence:
        tokens = []
        for name in step.get("names", []):
            delta = step.get("deltas", {}).get(name)
            delta_text = "?" if delta is None else f"{int(delta):+}"
            tokens.append(f"{name} {delta_text}")

        wait = float(step.get("wait", 0))
        if wait < 0:
            tokens.append("-1")
        elif wait:
            tokens.append(f"{wait:g}")
        parts.append(" ".join(tokens))
    return " / ".join(parts) + " done"

def show_grip_sequence(sequence=None):
    if sequence is None:
        sequence = GRIP_DATA.get("grip_sequence", [])
    if not sequence:
        print("ℹ️  还没有设置抓取动作序列")
        return False

    print("\n🧭 当前抓取动作序列：")
    for i, step in enumerate(normalize_saved_sequence(sequence), 1):
        wait = float(step.get("wait", 0))
        wait_text = "运行时实时询问" if wait < 0 else f"{wait:g}秒"
        actions = " / ".join(
            f"{name} {step.get('deltas', {}).get(name, 0):+}"
            for name in step.get("names", [])
        )
        print(f"  {i}. {actions} → 停留 {wait_text}")
    return True

def prompt_grip_wait(default):
    while True:
        raw = input(f"该动作完成后停留秒数 [默认 {default:g}；-1=运行时实时询问]：").strip()
        if not raw:
            return float(default)
        try:
            value = float(raw)
            if value == -1 or 0 <= value <= 3600:
                return value
            print("⚠️  请输入 0~3600，或输入 -1 表示运行时实时询问")
        except ValueError:
            print("⚠️  请输入数字")

def edit_sequence_preset(name, initial_sequence, show_header=True):
    """交互修改一个命名动作预设；只有 done 才写入本地文件。"""
    draft = normalize_saved_sequence(initial_sequence)
    if show_header:
        print(f"\n当前 {name} 动作预设为: {format_grip_sequence_line(draft)}")
        print("命令：done=保存并结束 | undo=撤销上一动作 | clear=清空草稿 | cancel=放弃修改")
        print("请输入新的预设修改:")

    while True:
        raw = input("输入新的预设修改：").strip()
        raw, inline_done = strip_grip_sequence_done(raw)
        command = raw.strip().lower()

        if command in ("done", "finish", "ok", "完成") or (inline_done and not command):
            GRIP_DATA["sequence_presets"][name] = draft
            save_grip_data()
            print(f"✅ 已保存预设 {name}")
            print(f"当前 {name} 动作预设为: {format_grip_sequence_line(draft)}")
            return True

        if command == "cancel":
            print("已取消修改。")
            return False

        if command == "undo":
            if draft:
                draft.pop()
                print(f"当前 {name} 动作预设为: {format_grip_sequence_line(draft)}")
            else:
                print("没有可撤销的动作")
            continue

        if command == "clear":
            draft = []
            print("草稿已清空。")
            continue

        sequence, error = parse_grip_sequence_line(raw)
        if sequence is None:
            print(f"❌ 解析失败：{error}")
            print("示例：index +2000 3 / thumb_mid +2200 thumb_tip +3000 0")
            continue

        draft = sequence
        print(f"草稿预览: {format_grip_sequence_line(draft)}")
        if inline_done:
            GRIP_DATA["sequence_presets"][name] = draft
            save_grip_data()
            print(f"✅ 已保存预设 {name}")
            return True

def setup_grip_sequence():
    print("\n🧰 新建命名动作预设")
    print("格式：每步可写多个“舵机名 变化量”；步骤末尾数字是额外停留秒；步骤用 / 分隔")
    print("示例：thumb_mid +2200 thumb_tip +3000 0 / thumb_tip +3600 0")
    print("单舵机示例：index +2000 3 / middle +4000 2 / middle +5000 3")
    print("变化量相对当前锚点；+ 表示弯曲/收紧，- 表示放松。")
    print("停留秒可省略，默认 0；-1 表示运行时实时询问。")

    name = input("请输入保存的动作名字（如 seq1）：").strip().lower()
    if not name:
        print("❌ 预设名不能为空")
        return
    if name in GRIP_DATA["sequence_presets"]:
        confirm = input(f"⚠️  {name} 已存在，是否覆盖？(y/N)：").strip().lower()
        if confirm != 'y':
            print("已取消。")
            return

    edit_sequence_preset(name, [])

def get_saved_grip_delta(name):
    if name in THUMB_NAMES:
        value = GRIP_DATA["thumb_deltas"].get(name)
    else:
        value = GRIP_DATA["finger_safe"].get(name)
    return None if value is None else int(value)


SEQUENCE_TRACKING_ERROR_MIN = 600
SEQUENCE_TRACKING_ERROR_RATIO = 0.20
# 负载/电流这两项只写日志，不参与“是否拦停”的判断。
# 原因：move_and_measure() 的 before 取动作前、after 取动作后，「从松手到夹紧」这类正常
# 步骤本来就必然让负载从低位涨到高位（2026-09-19 实测正常夹取 load 变化 +1119/+1199）。
# 用差值区分不了“正常夹住物体”和“异常卡死”，而位置追踪误差能区分，所以只有它拦停。
# 保留这两个阈值只作为“值得记一笔”的门槛，用来在调试台日志里留受力痕迹。
SEQUENCE_LOAD_JUMP = 250
SEQUENCE_CURRENT_JUMP = 150


def check_sequence_step_feedback(deltas, before, after):
    """检查序列单步的到位和受力状态。

    返回 (reasons, notices)：
      reasons —— 位置追踪误差/读数失败，属于真异常，调用方应让用户确认是否停止；
      notices —— 负载/电流变化，只写日志的受力提示，单独出现不拦停。
    """
    reasons = []
    notices = []

    for name, target_delta in deltas.items():
        before_status = before.get(name, {})
        after_status = after.get(name, {})
        position = after_status.get("position")

        if position is None:
            reasons.append(f"{name}: 实际位置读取失败")
            continue

        actual_delta = position - base_positions[name]
        tracking_error = abs(actual_delta - target_delta)
        tracking_limit = max(
            SEQUENCE_TRACKING_ERROR_MIN,
            abs(target_delta) * SEQUENCE_TRACKING_ERROR_RATIO,
        )

        if tracking_error > tracking_limit:
            reasons.append(
                f"{name}: 目标 {target_delta:+} | 实际 {actual_delta:+} | 误差 {tracking_error} 步"
            )

        before_load = before_status.get("load")
        after_load = after_status.get("load")
        if before_load is not None and after_load is not None:
            load_jump = after_load - before_load
            if abs(load_jump) >= SEQUENCE_LOAD_JUMP:
                notices.append(
                    f"{name}: 负载 {before_load:+} → {after_load:+}（变化 {load_jump:+}）"
                )

        before_current = before_status.get("current")
        after_current = after_status.get("current")
        if before_current is not None and after_current is not None:
            current_jump = after_current - before_current
            if abs(current_jump) >= SEQUENCE_CURRENT_JUMP:
                notices.append(
                    f"{name}: 电流 {before_current:+} → {after_current:+}（变化 {current_jump:+}）"
                )

    return reasons, notices


def confirm_sequence_stop(reasons):
    """异常后复读状态，并让用户确认是否停止后续动作。

    2026-09-19 起**不再被调用**：序列反馈异常一律只提示、不打断后续步骤
    （与 09-14～09-16 的行为一致，详见 TECHNICAL.md 11 章 2026-09-19 记录）。
    定义与 GUI_PROMPTS 接线保留，方便日后要重新启用拦停时直接接回。
    """
    print("\n⛔ 序列安全检查发现问题：")
    for reason in reasons:
        print(f"  - {reason}")

    time.sleep(0.2)
    current = read_all_servo_pos()
    print("🔄 复读位置：")
    for name in SERVO_CONFIG:
        actual = current.get(name)
        offset = actual - base_positions[name] if actual is not None else None
        print(f"  {name:<12} 实际偏移 {format_value(offset)}")

    ask = GUI_PROMPTS.get("confirm_sequence_stop")
    if ask is not None:
        # GUI 模式：调试台会弹窗询问，不在后台线程里碰终端 input()。
        return bool(ask(reasons))
    answer = input("为了保护手指，是否停止后续序列？(Y/n)：").strip().lower()
    return answer != 'n'


def ask_runtime_wait_seconds():
    """预设步骤 wait=-1 时的运行时停留秒数询问。

    GUI 模式走弹窗回调，CLI 模式走终端 input；取消或非法输入都退回
    RUNTIME_ASK_WAIT_DEFAULT，不再像旧版那样静默固定睡 1 秒。
    """
    ask = GUI_PROMPTS.get("ask_wait_seconds")
    if ask is not None:
        value = ask()
        if value is None:
            print(f"ℹ️  未输入停留秒数，按默认 {RUNTIME_ASK_WAIT_DEFAULT:g} 秒执行")
            return RUNTIME_ASK_WAIT_DEFAULT
        return max(0.0, min(3600.0, float(value)))

    raw = input(f"该步停留秒数 [回车={RUNTIME_ASK_WAIT_DEFAULT:g}]：").strip()
    if not raw:
        return RUNTIME_ASK_WAIT_DEFAULT
    try:
        return max(0.0, min(3600.0, float(raw)))
    except ValueError:
        print(f"⚠️  输入无效，按默认 {RUNTIME_ASK_WAIT_DEFAULT:g} 秒执行")
        return RUNTIME_ASK_WAIT_DEFAULT


def run_grip_sequence(name=None):
    if name is None:
        presets = GRIP_DATA.get("sequence_presets", {})
        if not presets:
            print("❌ 还没有保存命名动作预设")
            return False
        print("\n📋 已保存预设:", ", ".join(presets.keys()))
        name = input("请输入要运行的预设名：").strip().lower()
        if name not in presets:
            print(f"❌ 无效预设名，可选：{', '.join(presets.keys())}")
            return False

    sequence = normalize_saved_sequence(GRIP_DATA["sequence_presets"].get(name, []))
    if not sequence:
        print(f"❌ 预设 {name} 是空的")
        return False

    all_moved = []
    for i, step in enumerate(sequence, 1):
        # 停止任务现在能中断序列：在每步开始前检查，在途指令撤不回来，但后续步骤不再执行。
        if CALIBRATION_STOP_EVENT.is_set():
            print("⏹️  已按停止请求中断序列，剩余步骤不再执行。")
            return False

        names = step.get("names", [])
        if not names:
            print(f"❌ 第 {i} 步没有有效舵机")
            return False

        missing_base = [name for name in names if name not in base_positions]
        if missing_base:
            print(f"❌ 第 {i} 步缺少上电基准：{', '.join(missing_base)}")
            return False

        deltas = {}
        missing = []
        saved_deltas = step.get("deltas", {})
        for name in names:
            delta = saved_deltas.get(name)
            if delta is None:
                delta = get_saved_grip_delta(name)
            if delta is None:
                missing.append(name)
            else:
                deltas[name] = int(delta)

        if missing:
            print(f"❌ 第 {i} 步缺少变化量：{', '.join(missing)}")
            return False

        wait = float(step.get("wait", 0))
        wait_text = "运行时询问" if wait < 0 else f"{wait:g}秒"
        action_text = " ".join(f"{name} {deltas[name]:+}" for name in names)
        print(f"\n▶️  第 {i}/{len(sequence)} 步：{action_text} → 停留 {wait_text}")
        if wait < 0:
            before, after = move_and_measure(deltas, wait_seconds=0.1)
            wait = ask_runtime_wait_seconds()
            if CALIBRATION_STOP_EVENT.is_set():
                print("⏹️  已按停止请求中断序列，剩余步骤不再执行。")
                return False
            time.sleep(wait)
        else:
            before, after = move_and_measure(deltas, wait_seconds=wait)

        reasons, notices = check_sequence_step_feedback(deltas, before, after)
        # 受力变化只留痕，不拦停：正常夹取本来就会让负载/电流大幅变化（见 SEQUENCE_LOAD_JUMP 注释）。
        for notice in notices:
            print(f"ℹ️  第 {i} 步受力记录：{notice}")
        if reasons:
            # 2026-09-19：回到 09-14～09-16 的行为——序列反馈异常只提示、不打断后续步骤。
            # 位置与受力四项都不再拦停；confirm_sequence_stop() 与 GUI 接线保留，但暂不调用。
            print("⚠️  序列反馈异常，继续下一步：" + "；".join(reasons))

        all_moved.extend(names)

    print("\n📊 最终抓取状态：")
    for name in dict.fromkeys(all_moved):
        status = read_servo_status(name)
        actual = status["position"] - base_positions[name] if status["position"] is not None else None
        print(f"  {name:<12} 实际偏移 {format_value(actual)}")
    return True

def save_current_grip(scope, confirm=False):
    """把当前实际位置保存为抓取姿态。GUI 传入 confirm=True 跳过终端确认。"""
    current = read_all_servo_pos()
    missing = [name for name in SERVO_CONFIG if name not in base_positions or current.get(name) is None]
    if missing:
        print(f"❌ 以下舵机位置或基准读取失败：{', '.join(missing)}")
        return False, "舵机位置或基准读取失败，未保存"

    current_deltas = {name: current[name] - base_positions[name] for name in SERVO_CONFIG}
    print("\n📋 将保存以下当前位置：")
    for name, delta in current_deltas.items():
        print(f"  {name:<12} 相对基准 {delta:+}")

    if scope == "all":
        label = "全部 6 个舵机位置作为抓取姿态"
        names = list(SERVO_CONFIG.keys())
    else:
        label = "index/middle/ring 当前位置作为三指抓取值"
        names = GRIP_TEST_FINGERS

    if not confirm:
        confirm = input(f"确认{label}？(y/N)：").strip().lower() == "y"
    if not confirm:
        print("已取消保存。")
        return False, "已取消保存"

    if scope == "all":
        for name in ("thumb_root", "thumb_mid", "thumb_tip"):
            GRIP_DATA["thumb_deltas"][name] = current_deltas[name]
    for name in GRIP_TEST_FINGERS:
        GRIP_DATA["finger_safe"][name] = current_deltas[name]
    if not save_grip_data():
        return False, "配置写入失败，未保存"
    print("✅ 当前抓取姿态已记住。之后菜单 8 → 1 会按这些相对变化量执行。")
    return True, "抓取姿态已保存"


def delete_sequence_preset(name=None):
    """删除命名动作预设。GUI 传名字，命令行留空则交互询问。"""
    presets = GRIP_DATA.get("sequence_presets", {})
    if not presets:
        print("ℹ️  当前还没有保存命名动作预设")
        return False, "当前没有可删除的动作预设"

    interactive = name is None
    if interactive:
        print("当前已保存的动作:", ", ".join(presets.keys()))
        name = input("请输入需要删除的动作：")

    name = str(name).strip().lower()
    if name not in presets:
        print(f"❌ 无效预设名，可选：{', '.join(presets.keys())}")
        return False, f"预设 {name} 不存在或已被删除"

    if interactive:
        confirm = input(f"确认删除预设 '{name}'？此操作不可自动撤销 (y/N)：").strip().lower()
        if confirm != 'y':
            print("已取消删除。")
            return False, "已取消删除"

    removed = presets.pop(name)
    if not save_grip_data():
        # 写盘失败就把预设放回内存表，避免界面列表和配置文件对不上。
        presets[name] = removed
        return False, "配置写入失败，预设未删除"

    print(f"✅ 已删除预设：{name}")
    return True, f"已删除预设：{name}"


def modify_sequence_preset():
    presets = GRIP_DATA.get("sequence_presets", {})
    if not presets:
        print("ℹ️  当前还没有保存命名动作预设")
        return

    print("当前已保存的动作:", ", ".join(presets.keys()))
    action = input("请选择操作：1=修改，2=删除，0=返回：").strip()
    if action == '0':
        return
    if action == '2':
        delete_sequence_preset()
        return
    if action != '1':
        print("❌ 无效选择")
        return

    name = input("请输入需要修改的动作：").strip().lower()
    if name not in presets:
        print(f"❌ 无效预设名，可选：{', '.join(presets.keys())}")
        return

    edit_sequence_preset(name, presets[name], show_header=True)


def run_saved_grip():
    while True:
        print("\n🦾 抓取姿态管理")
        print("  1. 运行已保存抓取姿态")
        print("  2. 保存当前位置：大拇指 + 三指")
        print("  3. 只保存当前位置：index/middle/ring")
        print("  4. 从当前位置开始测试临界（选择手指）")
        print("  5. 设置命名动作预设")
        print("  6. 修改或删除已保存动作")
        print("  0. 返回主菜单")
        choice = input("请选择：").strip()
        if choice == '0':
            return
        if choice == '2':
            save_current_grip("all")
            return
        if choice == '3':
            save_current_grip("fingers")
            return
        if choice == '4':
            calibrate_grip_critical_from_current()
            return
        if choice == '5':
            setup_grip_sequence()
            return
        if choice == '6':
            modify_sequence_preset()
            return
        if choice != '1':
            print("❌ 无效选择")
            continue

        presets = GRIP_DATA.get("sequence_presets", {})
        if not presets:
            print("ℹ️  当前还没有保存命名动作预设。")
            if input("是否现在设置？(Y/n)：").strip().lower() != 'n':
                setup_grip_sequence()
            if not GRIP_DATA.get("sequence_presets"):
                return

        print("\n📋 已保存预设:", ", ".join(GRIP_DATA["sequence_presets"].keys()))
        name = input("请输入要运行的预设名：").strip().lower()
        if name not in GRIP_DATA["sequence_presets"]:
            print(f"❌ 无效预设名，可选：{', '.join(GRIP_DATA['sequence_presets'].keys())}")
            return

        preview = format_grip_sequence_line(GRIP_DATA["sequence_presets"][name])
        confirm = input(f"当前锚点运行 {name}: {preview} (y/N)：").strip().lower()
        if confirm not in ("y", "yes"):
            print("已取消运行。")
            return
        run_grip_sequence(name)
        return

# ===================== 主交互菜单 =====================
def handle_menu_choice(choice):
    """执行单个菜单功能；异常由主循环捕获后继续运行。"""
    if choice == '1':
        show_current_pos()

    elif choice == '2':
        print("\n💡 可用舵机：", ", ".join(SERVO_CONFIG.keys()))
        servo_name = input("请输入舵机名称：").strip().lower()
        if servo_name not in SERVO_CONFIG:
            print("❌ 无效的舵机名称！")
            return

        try:
            target_delta = int(input("请输入相对基准变化量（如 +1500 / -800 / 0）：").strip())
        except ValueError:
            print("❌ 请输入整数变化量！")
            return

        move_servos({servo_name: target_delta})

    elif choice == '3':
        reset_all_servos()

    elif choice == '4':
        show_servo_params()

    elif choice == '5':
        record_middle_drift()

    elif choice == '6':
        change_servo_base()

    elif choice == '7':
        calibrate_grip_critical()

    elif choice == '8':
        run_saved_grip()

    else:
        print("❌ 无效选项，请输入0-8之间的数字")


if __name__ == "__main__":
    if "--cli" not in sys.argv:
        import soft_hand_gui
        soft_hand_gui.run_gui(sys.modules[__name__])
        sys.exit(0)
    print("\n" + "=" * 55)
    print("🚀 软体手舵机相对变化量控制系统")
    print("=" * 55)
    print(f"📌 舵机数量：{len(SERVO_CONFIG)}个 | 控制方式：上电基准 + 相对变化量")
    print(f"💡 微调步长：±{STEP_DELTA}步 | 目标限幅：±{POSITION_LIMIT}步 | 上电自动记录基准")

    try:
        while True:
            print("\n" + "=" * 55)
            print("📋 功能菜单")
            print("=" * 55)
            print("  1. 查看当前位置和相对基准变化量")
            print("  2. 单个舵机控制（输入变化量）")
            print("  3. 全局复位（回到上电基准位置）")
            print("  4. 只读参数检查（HLS3612M）")
            print("  5. 中指漂移记录")
            print("  6. 修改单个舵机基准")
            print("  7. 抓取临界步数标定")
            print("  8. 抓取姿态管理（运行/保存/动作预设/临界测试）")
            print("  0. 退出程序")
            print("=" * 55)

            try:
                choice = input("请输入选项数字：").strip()

                if choice == '0':
                    print("\n👋 正在退出程序...")
                    break

                handle_menu_choice(choice)
            except KeyboardInterrupt:
                print("\n⚠️  当前功能已中断，已返回菜单")
            except (IOError, OSError) as exc:
                print(f"❌ 功能执行失败，已返回菜单：{exc}")
            except Exception as exc:
                print(f"❌ 功能出现未预期错误，已返回菜单：{type(exc).__name__}: {exc}")
    finally:
        if portHandler is not None and portHandler.is_open:
            portHandler.closePort()
        print("✅ 串口已关闭，程序退出")
