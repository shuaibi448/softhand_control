from __future__ import annotations

from dataclasses import dataclass, field
import math

import numpy as np

from .config import CHANNELS, POSES
from .thumb import root_fraction


@dataclass(frozen=True)
class Observation:
    captured: float
    valid: bool
    features: dict[str, float] = field(default_factory=dict)
    gesture: str = "None"
    score: float = 0.
    hand: str = ""
    reason: str = "未检测到手"
    simulated: bool = False
    source: str = "unknown"
    thumb_direction: tuple[float, float, float] | None = None
    media_seconds: float | None = None


def bend_features(points):
    """Dimensionless bend proxies, not physical joint-angle measurements."""
    pts = np.asarray(points, dtype=float)
    if pts.shape != (21, 3) or not np.isfinite(pts).all():
        raise ValueError("手部关键点须为有限的21×3数组")

    def bend(a, b, c):
        u, v = pts[a] - pts[b], pts[c] - pts[b]
        denom = float(np.linalg.norm(u) * np.linalg.norm(v))
        if denom < 1e-10:
            raise ValueError("手部关键点重合，无法计算弯曲指标")
        return 1. - float(np.arccos(np.clip(np.dot(u, v) / denom, -1., 1.))) / math.pi

    return dict(zip(CHANNELS, (bend(0, 1, 2), bend(1, 2, 3), bend(2, 3, 4),
                              (bend(5, 6, 7) + bend(6, 7, 8)) / 2,
                              (bend(9, 10, 11) + bend(10, 11, 12)) / 2,
                              (bend(13, 14, 15) + bend(14, 15, 16)) / 2)))


def normalize(features, config, thumb_direction=None):
    result = {}
    for name in CHANNELS:
        value = float(features[name])
        if not math.isfinite(value):
            raise ValueError("弯曲指标非有限")
        item = config["channels"][name]
        poses = item.get("palm_directions")
        if poses is not None:
            if thumb_direction is not None and len(poses) == 2:
                result[name] = root_fraction(thumb_direction, poses)
            continue
        lo, hi = item["human_open"], item["human_closed"]
        if lo is not None and hi is not None and abs(hi - lo) >= 0.05:
            value = (value - lo) / (hi - lo)
        result[name] = max(0., min(1., value))
    return result


def servo_targets(values, config):
    targets = {}
    for name, item in config["channels"].items():
        if item["enabled"] and item["closed_delta"] is not None:
            if name == "thumb_root" and item.get("palm_directions") is not None and name not in values:
                continue
            value = float(values[name])
            if not math.isfinite(value):
                raise ValueError("目标比例非有限")
            value = max(0., min(1., value))
            points = item.get("curve_points", [])
            if points:
                ratios = [0.] + [point["ratio"] for point in points] + [1.]
                deltas = [item["open_delta"]] + [point["delta"] for point in points] + [item["closed_delta"]]
                targets[name] = round(float(np.interp(value, ratios, deltas)))
            else:
                targets[name] = round(item["open_delta"] + value * (item["closed_delta"] - item["open_delta"]))
    return targets


class Planner:
    def __init__(self, config):
        self.config = config
        self.filtered = None
        self.candidate = None
        self.since = None
        self.last_hand = self.last_source = None

    def reset(self):
        self.filtered = self.candidate = self.since = self.last_hand = self.last_source = None

    def update(self, obs):
        if not obs.valid:
            self.reset()
            return None, ""
        if self.last_hand is not None and (obs.hand != self.last_hand or obs.source != self.last_source):
            self.reset()
        self.last_hand = obs.hand
        self.last_source = obs.source
        values = normalize(obs.features, self.config, obs.thumb_direction)
        alpha = self.config["alpha"]
        self.filtered = values if self.filtered is None else {
            name: alpha * value + (1 - alpha) * self.filtered.get(name, value)
            for name, value in values.items()}
        gesture = obs.gesture if obs.score >= self.config["gesture_score"] else "None"
        stamp = obs.media_seconds if obs.media_seconds is not None else obs.captured
        if gesture != self.candidate or self.since is None or stamp < self.since:
            self.candidate, self.since = gesture, stamp
        stable = gesture if (gesture != "None" and stamp - self.since >= self.config["gesture_hold_seconds"]) else ""
        if self.config["mode"] == "follow":
            return self.filtered.copy(), stable
        pose = self.config["gesture_map"].get(stable)
        return (POSES[pose].copy() if pose else None), stable


class SlewLimiter:
    def __init__(self, initial, rate, now):
        self.values = {k: float(v) for k, v in initial.items()}
        self.rate = rate
        self.last_time = now

    def update(self, targets, now):
        # Do not accumulate a large catch-up jump after a stalled loop.
        dt = min(0.2, max(0., now - self.last_time))
        self.last_time = now
        for name, target in targets.items():
            current = self.values[name]
            amount = self.rate * dt
            self.values[name] = current + max(-amount, min(amount, target - current))
        return {k: round(v) for k, v in self.values.items() if k in targets}
