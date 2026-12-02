from __future__ import annotations

import hashlib
import importlib.metadata
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_SHA256 = "97952348cf6a6a4915c2ea1496b4b37ebabc50cbbf80571435643c455f2b0482"


def check():
    from gesture_hand.config import load, validate
    validate(load())
    print("[OK] 配置结构与范围")
    for package in ("mediapipe", "numpy", "opencv-contrib-python", "Pillow", "pyserial", "pywebview"):
        print("[OK]", package, importlib.metadata.version(package))
    model = ROOT / "models" / "gesture_recognizer.task"
    if hashlib.sha256(model.read_bytes()).hexdigest() != MODEL_SHA256:
        raise ValueError("模型哈希不符，请恢复下载的官方版本1模型")
    print("[OK] 模型存在，SHA256正确，大小", model.stat().st_size)
    manifest = ROOT / "SOURCES.json"
    if manifest.exists():
        for item in json.loads(manifest.read_text(encoding="utf-8"))["copied_files"]:
            path = ROOT / item["destination"]
            if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                raise ValueError("复制代码发生变化：" + str(path))
        print("[OK] 项目副本哈希（含已登记的本地补丁）")
    print("检查完成；没有打开摄像头、串口或发送任何指令。")
    return 0
