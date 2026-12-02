"""A camera FPS request is a driver hint, never a guaranteed measured rate."""
import math


def validate_fps(value):
    if type(value) not in (int, float) or not math.isfinite(value) or (value != 0 and not 1 <= value <= 120):
        raise ValueError('相机请求帧率须为0（默认）或1～120 FPS')
    return float(value)
