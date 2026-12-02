"""由操作者控制的 HLS 手部台架。采集的姿态只适用于采集时的连接和基准。"""
from __future__ import annotations

import time
import threading
import uuid
from .capabilities import FINGERS
from gesture_hand.config import CHANNELS, LABELS, SERVO_IDS, load
from gesture_hand.robot import (Project10Hand, _remove_base_snapshot,
                                _restore_base_snapshot, _save_base_snapshot)

# 调试页使用固定的通道名称和舵机编号。
HAND_CHANNELS = [{'name': n, 'label': LABELS[n], 'servo_id': SERVO_IDS[n]} for n in CHANNELS]

# 基准调试操作在抓取试验期间禁用，包含单通道调试和快照管理。
HAND_DEBUG_ACTIONS = frozenset({'hand_debug_move', 'hand_debug_read', 'hand_debug_reset',
                                'hand_base_set', 'hand_base_here', 'hand_base_restore',
                                'hand_rebase', 'hand_snapshot_save', 'hand_snapshot_restore',
                                'hand_snapshot_delete'})


class HandBench:
    def __init__(self, backend=None, config_loader=load):
        self.inhibit = threading.Event()
        self.connection_id = None
        self.owner_deadline = 0.
        self.hand = backend or Project10Hand()
        self.config_loader = config_loader
        self.poses = {}
        self.pose_limits = {}
        self.pose_sources = {}
        self.pending = None
        self.latched = False
        self.torque_off_confirmed = {}
        self.last_readings = {}
        # 状态页轮询只显示缓存的相对偏移，避免界面刷新占用控制串口。
        self.last_feedback = {}

    def snapshot(self):
        hand = self.hand
        return {'connected': hand.connected, 'connection': self.connection_id, 'poses': list(self.poses),
                'torque_off_confirmed': dict(self.torque_off_confirmed),
                'pending': self.pending, 'stopped': self.latched, 'tactile_available': False,
                'channels': HAND_CHANNELS,
                'bases': dict(getattr(hand, 'base', {}) or {}),
                'startup_bases': dict(getattr(hand, 'startup_base', {}) or {}),
                'base_history': {kind: [dict(id=item['id'], time=item['time'], positions=dict(item['positions']))
                                        for item in items]
                                 for kind, items in (getattr(hand, 'base_history', None) or {}).items()},
                'feedback': dict(self.last_feedback)}

    def disconnect(self):
        if self.pending:
            self.stop()
        self.hand.disconnect()
        self.connection_id = None
        self.poses.clear()
        self.pose_limits.clear()
        self.pose_sources.clear()
        self.pending = None
        self.latched = False
        self.torque_off_confirmed = {}
        self.last_feedback = {}

    def stop(self):
        self.inhibit.set()
        self.latched = True
        self.pending = None
        self.torque_off_confirmed = dict.fromkeys(CHANNELS, False)
        result = self.hand.emergency_stop()
        self.torque_off_confirmed = {name: bool(result.get(name, (False, ''))[0]) for name in CHANNELS}
        missing = [LABELS[name] for name, ok in self.torque_off_confirmed.items() if not ok]
        if missing:
            raise ValueError('未确认关力矩：' + '、'.join(missing) + '。请检查实物及供电')
        return {'torque_off': result}

    def feedback(self):
        if not self.hand.connected:
            raise ValueError('请先连接软体手')
        core = self.hand.core
        with core.SERVO_LOCK:
            values = {name: core.read_feedback(name) for name in CHANNELS}
        if any(pos is None or moving is None for pos, moving in values.values()):
            raise ValueError('六路位置或运动反馈未读齐')
        return {name: {'absolute': pos, 'offset': pos - self.hand.base[name], 'moving': bool(moving)}
                for name, (pos, moving) in values.items()}

    def action(self, action, args, observation_valid=None):
        if action == 'hand_connect':
            port = args.get('port')
            if self.hand.connected or not isinstance(port, str) or not port.strip():
                raise ValueError('请先断开旧连接，并填写现场确认的串口')
            self.hand.connect(port.strip())
            self.connection_id = uuid.uuid4().hex
            self.latched = False
            self.torque_off_confirmed = {}
            self.inhibit.clear()
            try:
                self.last_feedback = self.hand.read_offsets()
            except Exception:
                self.last_feedback = {}
            return {'hand': self.snapshot(), 'baseline': dict(self.hand.base)}
        if action == 'hand_disconnect':
            self.disconnect()
            return {'hand': self.snapshot()}
        if action == 'hand_estop':
            return self.stop()
        if action in HAND_DEBUG_ACTIONS:
            return self.debug_action(action, args)
        readings = self.feedback()
        if action == 'hand_read':
            self.last_feedback = {k: v['offset'] for k, v in readings.items()}
            return {'feedback': readings, 'hand': self.snapshot()}
        if self.latched or self.inhibit.is_set():
            raise ValueError('已关力矩，请现场检查后重新连接')
        name = args.get('name')
        if not isinstance(name, str) or not name.strip() or len(name) > 64:
            raise ValueError('请填写有效的实测姿态名称')
        name = name.strip()
        if any(r['moving'] for r in readings.values()):
            raise ValueError('有舵机仍在运动')
        cfg = self.config_loader()
        enabled = {k: v for k, v in cfg['channels'].items() if v['enabled']}
        registering = action == 'hand_register_endpoint'
        if registering and (args.get('confirmed') is not True or args.get('endpoint') not in ('open','closed') or not args.get('fingers')):
            raise ValueError('请核对本次基准，选择手指并确认实测张开或闭合端点')
        if (action == 'hand_capture' or registering) and args.get('fingers') is not None:
            fingers = args['fingers']
            if not isinstance(fingers, list) or not fingers or any(f not in FINGERS for f in fingers):
                raise ValueError('请选择实际参加本模板的手指')
            chosen = {c for f in fingers for c in FINGERS[f]['channels']}
            if not chosen <= enabled.keys():
                raise ValueError('所选手指存在未启用的通道')
            enabled = {k:v for k,v in enabled.items() if k in chosen}
        playing = action in ('hand_preview', 'hand_play')
        if playing and name in self.poses:
            enabled = {k:v for k,v in enabled.items() if k in self.poses[name]}
        if not enabled or any(item['closed_delta'] is None or item['closed_delta'] == item['open_delta']
                              for item in enabled.values()):
            raise ValueError('请在手势控制台配置已实测的通道端点')
        if action == 'hand_capture' or registering:
            if self.pending:
                raise ValueError('请先验收上一动作或停止')
            if name in self.poses:
                raise ValueError('该名称在本次连接中已使用')
            targets = {k: (v[args['endpoint'] + '_delta'] if registering else readings[k]['offset'])
                       for k, v in enabled.items()}
        elif playing:
            if self.pending or (action == 'hand_play' and args.get('confirmed') is not True) or name not in self.poses:
                raise ValueError('请先验收上一动作并确认本次已采集的姿态')
            targets = self.poses[name]
            if set(targets) != set(enabled):
                raise ValueError('通道设置已改变，请重新采集姿态')
        else:
            raise ValueError('未知手部调试操作')
        limits = {k: (v['open_delta'], v['closed_delta']) for k,v in enabled.items()}
        if playing and limits != self.pose_limits[name]:
            raise ValueError('端点已变更，请重新采集姿态')
        for k, target in targets.items():
            lo, hi = sorted([enabled[k]['open_delta'], enabled[k]['closed_delta']])
            if not lo <= target <= hi or not lo <= readings[k]['offset'] <= hi:
                raise ValueError(f'{k} 超出本次实测端点')
        plan = {'name': name, 'connection': self.connection_id, 'speed': cfg['speed'],
                'channels': {k: {'baseline': self.hand.base[k], 'delta': v, 'absolute': self.hand.base[k] + v}
                             for k, v in targets.items()}}
        if action == 'hand_preview':
            return {'plan': plan, 'feedback': readings}
        if action == 'hand_play' and 'reviewed' in args and args['reviewed'] != plan:
            raise ValueError('连接、基准或速度已改变，请重新预览')
        if action == 'hand_capture' or registering:
            self.pose_sources[name] = args['endpoint'] + '_endpoint' if registering else 'stationary_readback'
            self.poses[name] = targets
            self.pose_limits[name] = limits
        else:
            self.owner_deadline = time.monotonic() + 5.
            self.pending = {'name': name, 'started': time.monotonic(), 'targets': targets, 'owner': args.get('owner')}
            try:
                def permitted():
                    return not self.inhibit.is_set() and (observation_valid is None or observation_valid())
                # 串口回读期间也可能触发急停或丢失目标，底层发包前须再次调用同一个检查。
                if not permitted() or not self.hand.move(targets, cfg['speed'], can_send=permitted):
                    raise ValueError('发送被取消')
            except Exception:
                self.stop()
                raise
        return {'feedback': readings, 'plan': plan, 'hand': self.snapshot()}

    def _poses_cleared(self):
        if not self.poses:
            return ''
        self.poses.clear()
        self.pose_limits.clear()
        self.pose_sources.clear()
        return '；已采集姿态全部失效，请重新采集核对'

    def _baseline_changed(self, message):
        message += self._poses_cleared()
        self.last_feedback = {}
        self.last_readings = {}
        try:
            self.last_feedback = self.hand.read_offsets()
        except Exception as exc:
            raise ValueError(f'基准已更新，回读失败：{exc}。请重新读取反馈并核对后再采集姿态。') from exc
        return {'hand': self.snapshot(), 'feedback': dict(self.last_feedback), 'message': message}

    def debug_action(self, action, args):
        """处理操作者指定的单通道调试目标和基准，与手势控制台的规则一致。

        调试目标可超出抓取姿态的已采集端点，仍受舵机驱动层的限位检查。
        修改基准不会下发运动指令。零点改变后，旧姿态的偏移须重新采集。
        自动快照在断开时失效，手动快照写入磁盘，重连后仍可使用。
        """
        if not self.hand.connected:
            raise ValueError('请先连接软体手')
        name = args.get('name')
        if action == 'hand_debug_read':
            self.last_feedback = self.hand.read_offsets()
            return {'hand': self.snapshot()}
        if action == 'hand_debug_move':
            if 'connection' in args and args['connection'] != self.connection_id:
                raise ValueError('软体手连接已改变，请重新选择调试目标')
            if self.latched or self.inhibit.is_set():
                raise ValueError('已关力矩，请现场检查后重新连接')
            if self.pending:
                raise ValueError('上一动作仍在位置回读；请先验收或停止')
            if name not in CHANNELS:
                raise ValueError('无效通道')
            try:
                target = int(args.get('value'))
            except (TypeError, ValueError):
                raise ValueError('目标值必须是整数步数') from None
            if args.get('mode', 'offset') == 'offset':
                target += self.hand.base[name]
            if not -20000 <= target <= 20000:
                raise ValueError('目标超出 ±20000')
            try:
                speed = int(args.get('speed'))
            except (TypeError, ValueError):
                raise ValueError('速度必须是 1–60 的整数') from None
            if not 1 <= speed <= 60:
                raise ValueError('速度必须在 1–60')
            def permitted():
                return not self.inhibit.is_set() and not self.latched
            if not self.hand.move_absolute({name: target}, speed, can_send=permitted):
                raise ValueError('发送被取消')
            self.last_feedback = dict(getattr(self.hand, 'last_feedback', {}) or {})
            return {'hand': self.snapshot()}
        if action == 'hand_debug_reset':
            # 受信基准复位（vendor send_reset）：停在外包络外的远端点也能一步回基准
            connection = args.get('connection')
            if not connection or connection != self.connection_id:
                raise ValueError('软体手连接已改变，请重新核对复位目标')
            if self.latched or self.inhibit.is_set():
                raise ValueError('已关力矩，请现场检查后重新连接')
            if self.pending:
                raise ValueError('上一动作仍在位置回读；请先验收或停止')
            if name not in CHANNELS:
                raise ValueError('无效通道')
            def permitted():
                return connection == self.connection_id and not self.inhibit.is_set() and not self.latched
            if not self.hand.reset_to_base([name], can_send=permitted):
                raise ValueError('发送被取消')
            self.last_feedback = dict(getattr(self.hand, 'last_feedback', {}) or {})
            return {'hand': self.snapshot()}
        if action == 'hand_snapshot_save':
            kind = args.get('kind')
            if kind not in ('auto', 'manual'):
                raise ValueError('快照类型无效')
            snap = _save_base_snapshot(self.hand, kind, persistent=kind == 'manual')
            self.last_feedback = self.hand.read_offsets()
            return {'hand': self.snapshot(),
                    'message': ('手动基准快照已保存：' if kind == 'manual' else '自动快照已保存：')
                               + snap['time'] + '（六路）'}
        if action == 'hand_snapshot_delete':
            kind = args.get('kind')
            if kind not in ('auto', 'manual'):
                raise ValueError('快照类型无效')
            item = _remove_base_snapshot(self.hand, kind, args.get('snapshot_id'))
            return {'hand': self.snapshot(), 'message': f'已删除{kind}快照（{item["time"]}）'}
        if self.pending:
            raise ValueError('上一动作仍在位置回读；请先验收或停止，再更改基准')
        if action == 'hand_rebase':
            previous, new = self.hand.set_current_as_base()
            drift = '，'.join(f'{LABELS[n]}{new[n] - previous[n]:+d}' for n in CHANNELS)
            return self._baseline_changed(f'基准已重设为当前姿态（各路零点漂移：{drift}）')
        if action == 'hand_snapshot_restore':
            kind = args.get('kind')
            if kind not in ('auto', 'manual'):
                raise ValueError('快照类型无效')
            item, previous, new = _restore_base_snapshot(self.hand, kind, args.get('snapshot_id'))
            drift = '，'.join(f'{LABELS[n]}{new[n] - previous[n]:+d}'
                              for n in CHANNELS if previous[n] != new[n]) or '无变化'
            return self._baseline_changed(f'已恢复{kind}快照（{item["time"]}）：{drift}')
        if name not in CHANNELS:
            raise ValueError(f'无效舵机：{name}')
        if action == 'hand_base_set':
            previous, new = self.hand.set_servo_base_value(name, args.get('value'))
            change = '未改动' if previous == new else f'{previous} → {new} 步'
            message = f'{LABELS[name]} 基准 {change}（改基准不驱动舵机）'
        elif action == 'hand_base_here':
            previous, new = self.hand.set_current_as_servo_base(name)
            change = '未改动' if previous == new else f'{previous} → {new} 步'
            message = f'{LABELS[name]} 基准记为当前位置：{change}'
        elif action == 'hand_base_restore':
            previous, new = self.hand.restore_startup_base(name)
            change = '未改动' if previous == new else f'{previous} → {new} 步'
            message = f'{LABELS[name]} 基准恢复为启动基准：{change}'
        else:
            raise ValueError('未知手部调试操作')
        return self._baseline_changed(message)

    def check_motion(self):
        if not self.pending:
            return
        try:
            readings = self.feedback()
            core = self.hand.core
            self.last_readings = readings
            if all(not readings[k]['moving'] and abs(readings[k]['offset']-v) <= core.SETTLE_POSITION_TOLERANCE
                   for k, v in self.pending['targets'].items()):
                self.pending = None
            elif time.monotonic() - self.pending['started'] >= core.RESET_TIMEOUT:
                raise ValueError('位置回读超时')
        except Exception:
            self.stop()
            raise
