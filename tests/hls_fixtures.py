"""Isolated data and bus doubles for controller regression tests."""
import copy
from gesture_hand.config import CHANNELS, validate
from gesture_hand.robot import _checked_base

# Tests that exercise the envelope guard set this to True; None follows the
# runtime switch (config.ENVELOPE_ENABLED), which is OFF by default.
_ENVELOPE_FORCE = None


def envelope_enabled():
    if _ENVELOPE_FORCE is not None:
        return _ENVELOPE_FORCE
    from gesture_hand import config
    return config.ENVELOPE_ENABLED


def vendor_offset_limits():
    """Per-servo offset envelope as the runtime core actually sees it.

    With the guard ON each channel's envelope is config.ENVELOPE_LIMITS (the
    vendor table plus config/offset_limits.json overrides, which robot._load
    writes into the core); with the guard OFF it is the global ±20000 (vendor
    TEST_LIMIT_MODE). A test override (_ENVELOPE_FORCE) wins over the switch.
    """
    from gesture_hand import config
    if not envelope_enabled():
        return {name: (-20000, 20000) for name in CHANNELS}
    return {name: (-config.ENVELOPE_LIMITS[name], config.ENVELOPE_LIMITS[name]) for name in CHANNELS}


def fixture_config(config):
    cfg = copy.deepcopy(config)
    cfg["endpoints_confirmed"] = True
    for item in cfg["channels"].values():
        start, end = item["open_delta"], item["closed_delta"]
        points = item.get("curve_points", [])
        virtual_points = ([{"ratio": p["ratio"], "delta": round(1000 * (p["delta"] - start) / (end - start))}
                           for p in points] if points and end is not None and end != start else [])
        item.update(enabled=True, open_delta=0, closed_delta=1000, human_open=0., human_closed=1.,
                    curve_points=virtual_points)
    return validate(cfg, for_live=True)


class FixtureHand:
    simulated = False

    def __init__(self):
        self.connected = False
        self.base = dict.fromkeys(CHANNELS, 0)
        self.startup_base = {}
        self.positions = self.base.copy()
        self.commands = []
        self.base_history = {"auto": [], "manual": []}

    def connect(self, _port=""):
        self.connected = True
        self.startup_base = self.base.copy()
        return self.base.copy()

    def read_offsets(self):
        return {name: self.positions[name] - self.base[name] for name in CHANNELS}

    def set_current_as_base(self):
        """Re-baseline at the current simulated pose; no motion, no persistence."""
        previous = self.base.copy()
        self.base = self.positions.copy()
        return previous, self.base.copy()

    def set_servo_base_value(self, name, value):
        """Set one servo's baseline to an explicit step value (no motion)."""
        new_base = _checked_base(name, value, 20000)  # vendor POSITION_LIMIT
        previous = self.base[name]
        self.base[name] = new_base
        return previous, new_base

    def set_current_as_servo_base(self, name):
        return self.set_servo_base_value(name, self.positions[name])

    def restore_startup_base(self, name):
        if name not in self.startup_base:
            raise ValueError(f"{name} 没有本次启动基准")
        return self.set_servo_base_value(name, self.startup_base[name])

    def move(self, deltas, speed, *, can_send=None):
        if not self.connected:
            raise RuntimeError("模拟总线未连接")
        if can_send is not None and not can_send():
            return False
        self.positions.update({name: self.base[name] + delta for name, delta in deltas.items()})
        self.commands.append(dict(deltas))
        return True

    def reset_to_base(self, names, *, speed=None, can_send=None):
        """Mirror the trusted base-reset path: no envelope check, targets are
        the live base values, positions land exactly on base."""
        if not self.connected:
            raise RuntimeError("模拟总线未连接")
        if can_send is not None and not can_send():
            return False
        self.positions.update({name: self.base[name] for name in names})
        self.commands.append({name: 0 for name in names})
        return True

    def move_absolute(self, targets, speed, *, can_send=None):
        """Baseline-debug motion: absolute servo positions, no baseline offset.

        Mirrors the real backend's guards so the debug page behaves identically
        on the simulator.
        """
        if not self.connected:
            raise RuntimeError("模拟总线未连接")
        clean = {}
        for name, target in targets.items():
            if name not in CHANNELS or isinstance(target, bool) or not isinstance(target, int):
                raise ValueError("目标必须为已知通道的整数绝对步数")
            if not -20000 <= target <= 20000:  # vendor POSITION_LIMIT
                raise ValueError("目标超出 ±20000，拒绝发送")
            # Mirror the real backend's pre-send envelope gate (when the guard
            # is enabled): the offset is measured from the CURRENT position,
            # and rejection is ValueError (controller pauses) instead of a
            # bus-faulting RuntimeError. With the guard OFF the limits are the
            # global ±20000 already enforced above.
            limits = vendor_offset_limits()
            low, high = limits.get(name, (-6600, 6600))
            offset = target - self.positions[name]
            if not low <= offset <= high:
                raise ValueError(f"{name}: 相对当前位置偏移 {offset:+} 超出范围 [{low:+}, {high:+}]")
            clean[name] = target
        if can_send is not None and not can_send():
            return False
        self.positions.update(clean)
        self.commands.append({name: target - self.base[name] for name, target in clean.items()})
        return True

    def emergency_stop(self):
        return {name: (True, "模拟力矩已关闭") for name in CHANNELS}

    def disconnect(self):
        self.connected = False
