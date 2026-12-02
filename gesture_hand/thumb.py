"""Thumb metacarpal direction in the operator's palm frame, independent of tip flexion."""
from __future__ import annotations

import math
import numpy as np


# Recognition tolerances for teaching a direction, independent of servo travel.
MIN_ROOT_ARC_DEG = 15
MAX_HOLD_SPREAD_DEG = 5


def palm_thumb_direction(points, hand):
    """Use wrist and knuckles for the frame; only CMC→MCP represents the thumb."""
    if hand not in ("Left", "Right"):
        return None
    p = np.asarray(points, dtype=float)
    if p.shape != (21, 3) or not np.isfinite(p).all():
        return None
    across = p[5] - p[17]
    forward = p[9] - p[0]
    thumb = p[2] - p[1]
    width, length, bone = map(np.linalg.norm, (across, forward, thumb))
    if min(width, length, bone) < 1e-8:
        return None
    across /= width
    normal = np.cross(across, forward / length)
    magnitude = np.linalg.norm(normal)
    if magnitude < .15:
        return None
    normal /= magnitude
    along = np.cross(normal, across)
    thumb /= bone
    side = 1 if hand == "Right" else -1
    return (float(thumb @ across), float(thumb @ along), float(thumb @ normal) * side)


def check_root_teaching(poses):
    if not isinstance(poses, dict) or not poses or poses.keys() - {"human_open", "human_closed"}:
        raise ValueError("拇指根部示教需要 A、B 两个姿态")
    for v in poses.values():
        if (not isinstance(v, (list, tuple)) or len(v) != 3
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in v)
                or not math.isclose(math.hypot(*v), 1., abs_tol=1e-4)):
            raise ValueError("拇指根部姿态方向无效，请重新采集")
    if len(poses) == 2:
        chord = math.dist(poses["human_open"], poses["human_closed"])
        if chord + 1e-12 < 2 * math.sin(math.radians(MIN_ROOT_ARC_DEG) / 2):
            raise ValueError(f"根部 A、B 方向差不足 {MIN_ROOT_ARC_DEG}°；保持指尖形状，让整根拇指靠向放松的食指")


def stable_root_direction(observations):
    if any(o.thumb_direction is None for o in observations):
        raise ValueError("掌面或拇指根部方向未读清，请让手腕、指根和拇指入镜后重采")
    samples = np.asarray([o.thumb_direction for o in observations])
    center = np.median(samples, axis=0)
    length = np.linalg.norm(center)
    if not np.isfinite(length) or length < 1e-8:
        raise ValueError("拇指根部方向不稳定，请保持姿态后重采")
    center /= length
    deviations = np.degrees(np.arccos(np.clip(samples @ center, -1, 1)))
    if np.percentile(deviations, 90) > MAX_HOLD_SPREAD_DEG:
        raise ValueError("拇指根部仍在摆动，请稳定后采集")
    return center.tolist()


def root_fraction(direction, poses):
    a = np.asarray(poses["human_open"])
    travel = np.asarray(poses["human_closed"]) - a
    ratio = (np.asarray(direction) - a) @ travel / (travel @ travel)
    return float(np.clip(ratio, 0., 1.))
