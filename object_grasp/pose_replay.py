"""Resolve camera observations against timestamped arm poses for offline review."""
from bisect import bisect_left
from fractions import Fraction
from math import isfinite

import numpy as np

from .core import finite_number


RECORDING_CLOCK = 'recording_received_monotonic'
MM_PER_UNIT = {'mm': 1., 'cm': 10., 'm': 1000.}


def _name(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label}缺失')
    return value


def _number(value, label):
    try:
        return finite_number(value, label)
    except OverflowError as exc:
        raise ValueError(f'{label}超出有效范围') from exc


def _time(value, label):
    _number(value, label)
    # Use the input's decimal representation for exact ties and tolerance boundaries.
    return Fraction(str(value))


def _time_output(value, label):
    try:
        return float(value)
    except OverflowError as exc:
        raise ValueError(f'{label}超出有效范围') from exc


def _rows(doc, key):
    rows = doc.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f'{key} 须为对象列表')
    return rows


def _xyz_mm(row, key, label):
    unit = row.get('unit')
    if not isinstance(unit, str) or unit not in MM_PER_UNIT:
        raise ValueError(f'{label}单位不明，须提供 mm、cm 或 m')
    values = row.get(key)
    if not isinstance(values, list) or len(values) != 3:
        raise ValueError(f'{label}须提供三个坐标分量')
    xyz = [_number(value, label) * MM_PER_UNIT[unit] for value in values]
    if not all(map(isfinite, xyz)):
        raise ValueError(f'{label}换算为 mm 后超出有效范围')
    return np.asarray(xyz)


def _apply(transform, point, source, target, label):
    if transform.get('from_frame') != source or transform.get('to_frame') != target or source == target:
        raise ValueError(f'{label}方向不符，需 {source} → {target}')
    values = transform.get('rotation')
    if not (isinstance(values, list) and len(values) == 3
            and all(isinstance(row, list) and len(row) == 3 for row in values)):
        raise ValueError(f'{label}须提供 3×3 旋转矩阵')
    rotation = np.asarray([[_number(value, label) for value in row] for row in values])
    if (np.max(np.abs(rotation)) > 1.000001 or
            not np.allclose(rotation.T @ rotation, np.eye(3), rtol=0, atol=1e-6)
            or not np.isclose(np.linalg.det(rotation), 1., rtol=0, atol=1e-6)):
        raise ValueError(f'{label}须使用右手系正交旋转矩阵（行列式 +1）')
    with np.errstate(over='ignore', invalid='ignore'):
        result = rotation @ point + _xyz_mm(transform, 'translation', label)
    if not np.isfinite(result).all():
        raise ValueError(f'{label}变换结果超出有效范围')
    return result


class PoseReplay:
    def __init__(self, doc, indices):
        self.doc = doc
        self.source = _name(doc.get('source'), '动态坐标数据来源')
        self.observations = {}
        for row in _rows(doc, 'observations'):
            role, frame = row.get('role'), row.get('frame')
            if (not isinstance(role, str) or role not in indices
                    or type(frame) is not int or not 0 <= frame < len(indices[role])):
                raise ValueError('观测须注明有效的相机角色和原录像帧号')
            if (role, frame) in self.observations:
                raise ValueError(f'重复观测 {role} 第 {frame} 帧')
            self.observations[role, frame] = row
        self.poses = _rows(doc, 'poses')
        self.times = [_time(row.get('time_s'), '臂位姿时间') for row in self.poses]
        if any(first >= second for first, second in zip(self.times, self.times[1:])):
            raise ValueError('臂位姿时间须严格递增且不可重复')
        self.mounts = doc.get('camera_to_tool', {})
        if not isinstance(self.mounts, dict) or any(not isinstance(row, dict) for row in self.mounts.values()):
            raise ValueError('camera_to_tool 须按相机角色填写安装变换对象')

    def evaluate(self, role, frame, received_s):
        obs = self.observations.get((role, frame))
        tool, base = self.doc.get('tool_frame'), self.doc.get('base_frame')
        result = dict(source=self.source, role=role, frame=frame, received_s=received_s,
                      from_frame=obs.get('frame_id') if obs else None, tool_frame=tool, to_frame=base,
                      unit='mm', pose_clock=self.doc.get('pose_clock'))
        try:
            self._evaluate(result, obs)
        except ValueError as exc:
            result['reason'] = str(exc)
        return result

    def _evaluate(self, result, obs):
        if obs is None:
            raise ValueError('当前原帧缺少相机三维观测')
        clock = self.doc.get('clock_relation')
        pose_clock = result['pose_clock']
        if (not isinstance(pose_clock, str) or not pose_clock.strip()
                or not isinstance(clock, dict) or clock.get('from_clock') != RECORDING_CLOCK
                or clock.get('to_clock') != pose_clock or clock.get('offset_s') is None):
            raise ValueError('时钟关系未知，需提供录像收帧时钟到臂位姿时钟的偏移')
        offset = _time(clock['offset_s'], '时钟偏移（秒）')
        query = _time(result['received_s'], '录像收帧时间') + offset
        result.update(query_s=_time_output(query, '对时后的观测时间'), offset_s=clock['offset_s'])
        if not self.times:
            raise ValueError('缺少臂位姿样本')
        limit = _time(clock.get('max_delta_ms'), '允许时间差（ms）')
        if limit < 0:
            raise ValueError('允许时间差不可为负数')
        right = bisect_left(self.times, query)
        # Compare both neighbouring times and prefer the earlier sample on ties.
        candidates = range(max(0, right - 1), min(len(self.times), right + 1))
        index = min(candidates, key=lambda idx: abs(self.times[idx] - query))
        delta = (self.times[index] - query) * 1000
        pose = self.poses[index]
        result.update(pose_index=index, pose_time_s=pose['time_s'],
                      delta_ms=_time_output(delta, '位姿样本时间差'),
                      max_delta_ms=clock['max_delta_ms'], pose=pose, observation=obs)
        if abs(delta) > limit:
            raise ValueError('最近臂位姿超出允许时间差')
        camera = _name(result['from_frame'], '相机坐标系')
        tool = _name(result['tool_frame'], '臂工具坐标系')
        base = _name(result['to_frame'], '臂基座坐标系')
        mount = self.mounts.get(result['role'])
        if mount is None:
            raise ValueError('本路缺少相机到臂工具的安装关系')
        result['mount'] = mount
        p_camera = _xyz_mm(obs, 'point', '相机观测')
        p_tool = _apply(mount, p_camera, camera, tool, '相机安装关系')
        p_base = _apply(pose, p_tool, tool, base, '臂位姿')
        result.update(in_tool_mm=p_tool.tolist(), in_base_mm=p_base.tolist())
