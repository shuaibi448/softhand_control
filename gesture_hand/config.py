from __future__ import annotations

import copy
import json
import logging
import math
import shutil
from datetime import datetime
from pathlib import Path

from .thumb import check_root_teaching

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "mapping.json"
CHANNELS = ("thumb_root", "thumb_mid", "thumb_tip", "index", "middle", "ring")
LABELS = dict(zip(CHANNELS, ("拇指根部", "拇指中部", "拇指指尖", "食指", "中指", "无名指")))
SERVO_IDS = dict(zip(CHANNELS, (6, 8, 5, 7, 4, 9)))
# Defaults: copied Project10 control_core.SERVO_OFFSET_LIMITS. These are software
# envelopes, not new measurements or guarantees for the current anchor.
DEFAULT_LIMITS = dict(zip(CHANNELS, (6200, 4500, 6600, 8000, 9000, 8500)))
ENVELOPE_PATH = ROOT / "config" / "offset_limits.json"
# Vendor control_core.POSITION_LIMIT: the only motion bound that stays in force
# when the per-servo envelope guard is switched off.
POSITION_LIMIT = 20000
MAX_CURVE_POINTS = 16

LOG = logging.getLogger(__name__)


def _load_envelope():
    """Per-servo offset guard switch and table from config/offset_limits.json.

    Formats accepted:
      {"enabled": false, "limits": {"middle": 11972, ...}}  current
      {"middle": 11972, ...}                                legacy flat table
                                                             (guard stays on)
    A missing file means the guard is OFF (operator decision 2026-12-01: the
    software envelope blocked real measured travel and locked the bus).
    Returns (enabled, limits); limits default to the copied vendor table.
    """
    enabled, limits = False, dict(DEFAULT_LIMITS)
    try:
        data = json.loads(ENVELOPE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return enabled, limits
    except (OSError, ValueError) as exc:
        raise ValueError(f"请修复 {ENVELOPE_PATH} 后重启：读取失败（{exc}）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"请修复 {ENVELOPE_PATH} 后重启：限位文件必须是对象")
    table = data
    if "limits" in data or "enabled" in data:
        enabled = data.get("enabled")
        if type(enabled) is not bool:
            raise ValueError(f"请修复 {ENVELOPE_PATH} 后重启：enabled 必须是布尔值 true 或 false")
        table = data.get("limits", {})
    else:
        enabled = True   # legacy flat table predates the switch: guard stays on
    if not isinstance(table, dict):
        raise ValueError(f"请修复 {ENVELOPE_PATH} 后重启：limits 必须是对象")
    for name, value in table.items():
        if name not in CHANNELS:
            continue
        if (type(value) not in (int, float) or not 1 <= value <= POSITION_LIMIT
                or int(value) != value):
            raise ValueError(f"请修复 {ENVELOPE_PATH} 后重启：{name} 限位必须是 1 至 {POSITION_LIMIT} 的整数")
        limits[name] = int(value)
    return enabled, limits


try:
    ENVELOPE_ENABLED, ENVELOPE_LIMITS = _load_envelope()
    ENVELOPE_ERROR = None
except ValueError as exc:
    # Keep existing mappings readable offline; the serial connection gate reports the cause.
    ENVELOPE_ERROR = str(exc)
    LOG.error("%s", ENVELOPE_ERROR)
    ENVELOPE_ENABLED, ENVELOPE_LIMITS = False, dict(DEFAULT_LIMITS)


def check_connection_envelope():
    if ENVELOPE_ERROR:
        raise ValueError(ENVELOPE_ERROR)
    if _load_envelope() != (ENVELOPE_ENABLED, ENVELOPE_LIMITS):
        raise ValueError(f"{ENVELOPE_PATH} 已更改，请重启后再连接实机")


# What the rest of the app validates against: the per-servo envelope when the
# guard is on, otherwise just the global ±POSITION_LIMIT.
LIMITS = ENVELOPE_LIMITS if ENVELOPE_ENABLED else {name: POSITION_LIMIT for name in CHANNELS}
GESTURES = {"Closed_Fist": "握拳", "Open_Palm": "张手", "Pointing_Up": "食指向上",
            "Thumb_Down": "拇指向下", "Thumb_Up": "拇指向上", "Victory": "剪刀手",
            "ILoveYou": "我爱你", "None": "未分类"}
HAND_CHOICES = {"任意单手": "Any", "左手": "Left", "右手": "Right"}
POSES = {
    "open": dict.fromkeys(CHANNELS, 0.0),
    "closed": dict.fromkeys(CHANNELS, 1.0),
    "point": dict(zip(CHANNELS, (0., 0., 0., 0., 1., 1.))),
    "victory": dict(zip(CHANNELS, (0., 0., 0., 0., 0., 1.))),
}
# key, minimum, maximum, must_be_integer
SETTING_RANGES = (("camera", 0, 30, True), ("width", 160, 7680, True),
                  ("height", 120, 4320, True), ("alpha", 0.01, 1., False),
                  ("stale_seconds", 0.1, 2., False), ("gesture_hold_seconds", 0.1, 3., False),
                  ("gesture_score", 0.1, 1., False),                   ("send_hz", 1., 20., False),
                  # Upper bound covers a full ±POSITION_LIMIT travel in one second
                  # so this limiter never bottlenecks the servo's own speed.
                  ("max_delta_per_second", 1., float(POSITION_LIMIT), False), ("speed", 1, 60, True))


def defaults():
    return {"schema_version": 1, "camera": 0, "width": 640, "height": 480,
            "hand": "Any", "mode": "follow", "alpha": 0.35,
            "stale_seconds": 0.5, "gesture_hold_seconds": 0.35, "gesture_score": 0.65,
            "send_hz": 10., "max_delta_per_second": 20000., "speed": 45,
            "endpoints_confirmed": False,
            "channels": {name: {"enabled": False, "open_delta": 0, "closed_delta": None,
                                "human_open": None, "human_closed": None,
                                "curve_points": []} for name in CHANNELS},
            "gesture_map": {"Open_Palm": "open", "Closed_Fist": "closed",
                            "Pointing_Up": "point", "Victory": "victory"}}


def _number(value, label, minimum, maximum, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数值")
    if not minimum <= value <= maximum or (integer and int(value) != value):
        raise ValueError(f"{label} 应在 {minimum}~{maximum} 范围" + ("，且为整数" if integer else ""))


def vision_settings(camera, width, height, hand_label):
    """Validate only what the vision thread reads.

    A half-filled mapping form must not block preview; mapping is validated
    on apply/arm instead.
    """
    parsed = {}
    for key, text in (("camera", camera), ("width", width), ("height", height)):
        try:
            value = int(text)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是整数") from None
        lo, hi = next((lo, hi) for k, lo, hi, integer in SETTING_RANGES if k == key)
        _number(value, key, lo, hi, True)
        parsed[key] = value
    if hand_label not in HAND_CHOICES:
        raise ValueError("识别哪只手选择无效")
    parsed["hand"] = HAND_CHOICES[hand_label]
    return parsed


def validate_curve_points(name, open_delta, closed_delta, points):
    """Only interior knots; the existing measured endpoints stay authoritative."""
    label = LABELS[name]
    if not isinstance(points, list) or len(points) > MAX_CURVE_POINTS:
        raise ValueError(f"{label} 的中间点必须为列表，最多{MAX_CURVE_POINTS}个")
    if not points:
        return
    if closed_delta is None or open_delta == closed_delta:
        raise ValueError(f"{label} 请先填写不同的两个实测舵机端点")
    _number(open_delta, label + " 张开端点", -LIMITS[name], LIMITS[name], True)
    _number(closed_delta, label + " 弯曲端点", -LIMITS[name], LIMITS[name], True)
    lower, upper = sorted((open_delta, closed_delta))
    direction = 1 if closed_delta > open_delta else -1
    previous_ratio, previous_delta = 0., open_delta
    for point in points:
        if not isinstance(point, dict) or set(point) != {"ratio", "delta"}:
            raise ValueError(f"{label} 的每个中间点须包含ratio和delta")
        ratio, delta = point["ratio"], point["delta"]
        _number(ratio, label + " 中间点比例", 0., 1.)
        _number(delta, label + " 中间点步数", lower, upper, True)
        if ratio - previous_ratio < 1e-6 or 1. - ratio < 1e-6:
            raise ValueError(f"{label} 的中间点比例须在0%与100%之间，严格递增且不重复")
        if direction * (delta - previous_delta) < 0:
            raise ValueError(f"{label} 的中间点步数须沿张开到弯曲方向单调变化")
        previous_ratio, previous_delta = ratio, delta


def _validated_channels(cfg, for_live):
    """Validate every channel in place; return the names left enabled."""
    active = []
    for name, item in cfg["channels"].items():
        if type(item.get("enabled")) is not bool:
            raise ValueError(f"{name} 的启用标记无效")
        _number(item.get("open_delta"), name + " 张开端点", -LIMITS[name], LIMITS[name], True)
        if item.get("closed_delta") is not None:
            _number(item["closed_delta"], name + " 弯曲端点", -LIMITS[name], LIMITS[name], True)
        for key in ("human_open", "human_closed"):
            if item.get(key) is not None:
                _number(item[key], name + key, 0., 1.)
        poses = item.get("palm_directions")
        if poses is not None:
            if name != "thumb_root":
                raise ValueError("掌面方向示教仅用于拇指根部")
            check_root_teaching(poses)
            if item["closed_delta"] is not None and item["closed_delta"] <= item["open_delta"]:
                raise ValueError("拇指根部 B（靠向食指）的实测步数必须大于 A（让开）")
        item.setdefault("curve_points", [])
        validate_curve_points(name, item["open_delta"], item["closed_delta"], item["curve_points"])
        if item["enabled"]:
            active.append(name)
            if for_live:
                if item.get("closed_delta") is None or item["closed_delta"] == item["open_delta"]:
                    raise ValueError(f"{LABELS[name]} 尚未填写不同的实测舵机端点")
                if cfg["mode"] == "follow":
                    if poses is not None:
                        if len(poses) != 2:
                            raise ValueError("请分别示教拇指根部 A（让开）与 B（靠向放松的食指）")
                        continue
                    if item.get("human_open") is None or item.get("human_closed") is None:
                        raise ValueError(f"{LABELS[name]} 尚未采集人手张开/弯曲端点")
                    if abs(item["human_closed"] - item["human_open"]) < 0.05:
                        raise ValueError(f"{LABELS[name]} 的人手端点差太小，请重新采集或禁用该通道")
    return active


def validate(config, *, for_live=False):
    cfg = copy.deepcopy(config)
    if cfg.get("schema_version") != 1:
        raise ValueError("不支持的配置版本")
    for key, lo, hi, integer in SETTING_RANGES:
        _number(cfg.get(key), key, lo, hi, integer)
    if cfg.get("mode") not in ("follow", "gesture") or cfg.get("hand") not in ("Any", "Left", "Right"):
        raise ValueError("跟随模式或左右手选择无效")
    if type(cfg.get("endpoints_confirmed")) is not bool:
        raise ValueError("端点确认标记必须为布尔值")
    if set(cfg.get("channels", {})) != set(CHANNELS):
        raise ValueError("映射必须包含现有六个通道")
    active = _validated_channels(cfg, for_live)
    mapping = cfg.get("gesture_map", {})
    if not isinstance(mapping, dict) or any(k not in GESTURES or k == "None" or v not in POSES for k, v in mapping.items()):
        raise ValueError("手势动作映射无效")
    if for_live and not active:
        raise ValueError("尚未启用任何通道：请在通道映射表勾选要启用的手指后，点「应用并保存配置」")
    if for_live and cfg["endpoints_confirmed"] is not True:
        raise ValueError("端点核对未确认：请先勾选页面底部的端点确认框，再点「应用并保存配置」（改基准或重连后会清空，需重新确认）")
    return cfg


def load(path=CONFIG_PATH):
    cfg = validate(json.loads(Path(path).read_text(encoding="utf-8"))) if Path(path).exists() else defaults()
    # Endpoints persist; permission to use them belongs to a live connection.
    cfg["endpoints_confirmed"] = False
    return cfg


def save(config, path=CONFIG_PATH):
    cfg = validate(config)
    cfg["endpoints_confirmed"] = False
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        shutil.copy2(path, path.with_name(f"{path.stem}.bak-{stamp}{path.suffix}"))
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
