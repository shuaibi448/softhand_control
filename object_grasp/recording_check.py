"""Check the offline files before creating an annotation session."""
from contextlib import ExitStack

import cv2

from .core import finite_number
from .trials import OUTCOMES
from tools.score_grasp_recording import (
    ROLES, frame_source, index_frames, nearest_pairs, open_recording, pair_delta_ms, pair_within_window,
    read_json, recording_setup,
)

ROLE_NAMES = {'palm': '手心', 'elbow': '手肘', 'single': '单路（未分角色）'}


def recorded_role_check(path):
    try:
        report = read_json(path / 'recording.json')
    except (OSError, ValueError):
        return None
    check = report.get('camera_role_check') if isinstance(report, dict) else None
    if (isinstance(check, dict) and type(check.get('camera')) is int and 0 <= check['camera'] <= 32
            and type(check.get('checked')) is bool):
        return {'camera': check['camera'], 'checked': check['checked']}
    return None


def recorded_trial_result(path):
    if path.name != 'trial.json':
        return None
    try:
        doc = read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get('id'), str) or not doc['id']:
        return None
    return dict(id=doc['id'], outcome=doc['state'] if doc.get('state') in OUTCOMES else None,
                dropped=doc['dropped'] if type(doc.get('dropped')) is bool else None,
                notes=doc['notes'] if isinstance(doc.get('notes'), str) else None,
                test_only=doc.get('test_only') is True)


def check_role(path, role, options):
    name = ROLE_NAMES[role]
    issues = []
    binding = options.get('binding')
    group = binding.get('session') if isinstance(binding, dict) else None
    result = dict(source=frame_source(options, []), calibration_group=group if isinstance(group, str) else None,
                  has_recorded_profile=isinstance(binding, dict) and isinstance(binding.get('recorded_profile'), dict),
                  camera_role_check=recorded_role_check(path),
                  size=None, index_frames=None, decoded_frames=None, decode='missing', issues=issues)
    if not path.is_dir() or not any((path / f).is_file() for f in ('frames.avi', 'frames.jsonl')):
        issues.append(f'缺少{name}录像。请补齐同一会话的 {role} 目录。')
        return result, []
    rows, stamps = [], []
    if not (path / 'frames.jsonl').is_file():
        issues.append(f'缺少 frames.jsonl。请从原会话找回{name}时间索引。')
    else:
        try:
            rows, stamps = index_frames(path, name, options.get('source'))
            result.update(index_frames=len(rows), source=frame_source(options, rows))
        except (OSError, ValueError) as exc:
            issues.append(f'时间索引无效（{exc}）。请恢复{name}原始索引。')

    if not (path / 'frames.avi').is_file():
        issues.append(f'缺少 frames.avi。请补齐{name}原视频。')
        return result, stamps
    decoded = 0
    size_problem = None
    try:
        with ExitStack() as stack:
            reader = open_recording(stack, path, name)
            advertised = reader.get(cv2.CAP_PROP_FRAME_COUNT)
            while True:
                ok, frame = reader.read()
                if not ok:
                    break
                size = [frame.shape[1], frame.shape[0]]
                if decoded == 0:
                    result['size'] = size
                indexed_size = rows[decoded].get('image_size') if decoded < len(rows) else None
                if size_problem is None and size != result['size']:
                    size_problem = f'第 {decoded} 帧的分辨率在录像中发生变化'
                if size_problem is None and indexed_size is not None and size != indexed_size:
                    size_problem = f'第 {decoded} 帧的索引分辨率 {indexed_size} 与解码尺寸 {size} 不一致'
                decoded += 1
            result.update(decoded_frames=decoded, decode='ok' if decoded else 'failed')
            if decoded == 0:
                issues.append(f'视频无可解码帧。请检查{name}原视频能否完整播放，必要时补录。')
            elif advertised > decoded:
                result['decode'] = 'partial'
                issues.append(f'容器记录 {int(advertised)} 帧，仅解码 {decoded} 帧。请找回完整的{name}视频或补录。')
    except (OSError, ValueError, cv2.error) as exc:
        result.update(decoded_frames=decoded, decode='partial' if decoded else 'failed')
        issues.append(f'视频打不开或解码失败（{exc}）。请检查{name}文件是否复制完整，必要时补录。')
    if result['index_frames'] is not None and decoded != len(rows) and result['decode'] != 'failed':
        issues.append(f'索引与录像不一致：时间索引 {len(rows)} 帧，实际解码 {decoded} 帧。'
                      f'请从同一会话恢复{name}视频及索引。')
    if size_problem:
        issues.append(f'{size_problem}。请核对{name}视频和索引来自同一会话，必要时补录。')
    return result, stamps


def check_recording(path, *, evidence_paths=None):
    folder = path.parent
    issues = []
    try:
        settings, paths = recording_setup(folder, validate_sources=False)
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        issues.append('会话元数据无法读取。请还原原始 session.json 或 trial.json，再重新检查。')
        settings, paths = {'roles': {r: {} for r in ROLES}}, {r: folder / r for r in ROLES}
    try:
        window = finite_number(settings.get('window_ms'), '配对时间窗')
        if window <= 0:
            raise ValueError('需要正数时间窗')
    except (ValueError, OverflowError):
        window = None
        issues.append('录像的配对时间窗未知。请找回原会话中的时间窗设置后再检查。')
    roles, times = {}, {}
    for role in ROLES:
        roles[role], times[role] = check_role(paths[role], role, settings['roles'][role])
    if evidence_paths is not None:
        evidence_paths.update(paths)
        single = paths.get('single', folder / 'single')
        if any((single / file).is_file() for file in ('frames.avi', 'frames.jsonl')):
            evidence_paths['single'] = single
            roles['single'], _ = check_role(single, 'single', {})
    palm, elbow = times['palm'], times['elbow']
    pairs = len(elbow) if palm and elbow else 0
    within = 0 if not pairs else None
    if pairs and window is not None:
        within = sum(pair_within_window(pair_delta_ms(palm[p], elbow[e]), window)
                     for p, e in nearest_pairs(palm, elbow, range(pairs)))
    if not pairs:
        issues.append('两路没有可配对的有效时间索引。请先处理对应角色的问题，再重新检查。')
    elif within == 0:
        issues.append('整段没有落入时间窗的帧对。请核对两路是同次采集且录制时段重叠，必要时同时补录双路。')
    return dict(path=str(path), trial_result=recorded_trial_result(path), roles=roles, issues=issues, pairs=pairs, within_window=within,
                window_ms=window, can_annotate=not issues and not any(roles[r]['issues'] for r in ROLES))
