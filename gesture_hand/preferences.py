"""Remember UI choices (image source, bus, theme) separately from all motor settings."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .config import ROOT

SOURCES = ("摄像头", "视频回放")
BUS_KINDS = ("HLS实机",)
THEME_NAMES = ("深色", "浅色")
PORT_MAX_LEN = 32
DEFAULT_STATE = {"source": SOURCES[0], "theme": THEME_NAMES[0],
                 "bus_kind": BUS_KINDS[0], "port": ""}
STATE_PATH = ROOT / "logs" / "ui_state.json"


def _state_path(path):
    """界面测试可用 GESTURE_UI_STATE 指到独立文件，避免污染真实偏好。"""
    if path is not None:
        return Path(path)
    override = os.environ.get("GESTURE_UI_STATE")
    return Path(override) if override else STATE_PATH


def load_state(path=None):
    """Unreadable or unknown values fall back to defaults; never raise for the UI."""
    state = dict(DEFAULT_STATE)
    try:
        data = json.loads(_state_path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return state
    except (OSError, ValueError):
        logging.warning("无法读取界面偏好，使用默认值", exc_info=True)
        return state
    if isinstance(data, dict):
        allowed = {"source": SOURCES, "theme": THEME_NAMES, "bus_kind": BUS_KINDS}
        for key, values in allowed.items():
            if data.get(key) in values:
                state[key] = data[key]
        port = data.get("port")
        if isinstance(port, str) and len(port.strip()) <= PORT_MAX_LEN:
            state["port"] = port.strip()
    return state


def save_state(state, path=None):
    if state.get("source") not in SOURCES:
        raise ValueError("画面来源无效")
    if state.get("theme") not in THEME_NAMES:
        raise ValueError("界面主题无效")
    if state.get("bus_kind") not in BUS_KINDS:
        raise ValueError("总线类型无效")
    port = state.get("port")
    if not isinstance(port, str) or len(port.strip()) > PORT_MAX_LEN:
        raise ValueError("串口号无效")
    path = _state_path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({**state, "port": port.strip()},
                                        ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        logging.warning("未能保存界面偏好，界面仍可使用", exc_info=True)
