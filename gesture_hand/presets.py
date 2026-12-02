"""Project16-owned action presets. The vendored Project10 data stays read-only."""
from __future__ import annotations

import copy
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import shutil

from .config import CHANNELS, LABELS, LIMITS, ROOT


def validate_sequence(sequence):
    if not isinstance(sequence, list) or not 1 <= len(sequence) <= 100:
        raise ValueError("动作须包含 1–100 个步骤")
    clean = []
    for index, step in enumerate(sequence, 1):
        if not isinstance(step, dict) or set(step) != {"names", "deltas", "wait"}:
            raise ValueError(f"第 {index} 步的动作数据无效")
        names, deltas, wait = step["names"], step["deltas"], step["wait"]
        if (not isinstance(names, list) or not names or len(names) > len(CHANNELS)
                or any(not isinstance(n, str) or n not in CHANNELS for n in names)
                or len(set(names)) != len(names)):
            raise ValueError(f"第 {index} 步请选择不重复的有效手指")
        if not isinstance(deltas, dict) or set(deltas) != set(names):
            raise ValueError(f"第 {index} 步须为每根所选手指填写目标步数")
        for name, value in deltas.items():
            if isinstance(value, bool) or not isinstance(value, int) or abs(value) > LIMITS[name]:
                raise ValueError(f"第 {index} 步 {LABELS[name]} 目标须为 ±{LIMITS[name]} 内的整数步数")
        if (isinstance(wait, bool) or not isinstance(wait, (int, float))
                or not math.isfinite(wait) or not 0 <= wait <= 3600):
            raise ValueError(f"第 {index} 步停留时间须在 0–3600 秒")
        clean.append({"names": list(names), "deltas": dict(deltas), "wait": float(wait)})
    return clean


def checked_name(name):
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 64
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("动作名称须为 1–64 个字符，不能包含控制字符")
    return name.strip()


class PresetStore:
    def __init__(self, path=None, seed_path=None):
        self.path = Path(path) if path is not None else ROOT / "config/action_presets.json"
        seed_path = Path(seed_path) if seed_path is not None else ROOT / "vendor/project10/config/servo_grip_config.json"
        self.load_error = ""
        seed = json.loads(seed_path.read_text(encoding="utf-8"))["sequence_presets"]
        self.data = {checked_name(n): validate_sequence(s) for n, s in seed.items()}
        if self.path.exists():
            try:
                document = json.loads(self.path.read_text(encoding="utf-8"))
                if (not isinstance(document, dict) or document.get("schema_version") != 1
                        or not isinstance(document.get("presets"), dict)):
                    raise ValueError("动作配置格式无效")
                loaded = {}
                for name, sequence in document["presets"].items():
                    if checked_name(name) != name:
                        raise ValueError("动作配置名称无效")
                    loaded[name] = validate_sequence(sequence)
                self.data = loaded
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.load_error = f"动作配置读取失败：{exc}；仅展示旧预设，请恢复配置文件后重启，原文件未覆盖"

    @property
    def revision(self):
        raw = json.dumps(self.data, sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def check_revision(self, revision):
        if self.load_error:
            raise ValueError(self.load_error)
        if revision != self.revision:
            raise ValueError("动作列表已变化，请重新加载页面后再操作；当前修改未覆盖")

    def _write(self, data):
        # Commit memory only after an atomic disk write. A failed write leaves
        # the existing actions and editor draft intact; no file is deleted.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        if self.path.exists():
            shutil.copy2(self.path, self.path.with_name(self.path.name + f".bak-{stamp}"))
        else:
            with self.path.with_name(self.path.name + f".bak-{stamp}").open("x", encoding="utf-8") as stream:
                json.dump({"schema_version": 1, "presets": self.data}, stream,
                          ensure_ascii=False, indent=2, allow_nan=False)
        temporary = self.path.with_name(self.path.name + f".tmp-{stamp}")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump({"schema_version": 1, "presets": data}, stream,
                      ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        temporary.replace(self.path)
        self.data = data

    def save(self, name, sequence, *, original=None, revision):
        self.check_revision(revision)
        name, sequence = checked_name(name), validate_sequence(sequence)
        if original is not None and original not in self.data:
            raise ValueError("原动作不存在，请重新加载页面")
        if name in self.data and name != original:
            raise ValueError("动作名称已存在，请换一个名称")
        draft = copy.deepcopy(self.data)
        if original is not None and name != original:
            draft.pop(original)
        draft[name] = sequence
        self._write(draft)
        return name

    def delete(self, name, *, revision):
        self.check_revision(revision)
        if name not in self.data:
            raise ValueError("动作不存在")
        draft = copy.deepcopy(self.data)
        draft.pop(name)
        self._write(draft)
