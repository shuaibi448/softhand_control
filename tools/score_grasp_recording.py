"""Score human-labelled frames from a Project16 dual recording using the workbench detectors."""
import argparse
from bisect import bisect_left
from contextlib import ExitStack
from fractions import Fraction
import json
import math
from pathlib import Path
import sys

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from object_grasp.core import detect, finite_number
from object_grasp.dual import ROLES
from object_grasp.role_geometry import FINGER_NAMES, RoleGeometry
from object_grasp.trials import trial_events, trial_recording_paths
from object_grasp.yolo_bridge import YoloBridge

FIXED_POSITION_ATOL_MM = 1e-6
OBSERVATION_SCENES = {'clear': '正常可见', 'approach': '接近', 'occlusion': '遮挡', 'crossing': '同类物体交叉'}
TARGET_IDENTITY = {
    'same': '同一实物', 'different': '不同实物', 'insufficient': '画面不足以判断',
}


def target_identity(pair):
    if 'target_identity' not in pair:
        return None
    decision = pair['target_identity']
    if not isinstance(decision, str) or decision not in TARGET_IDENTITY:
        raise ValueError('请选择有效的双路目标身份')
    if decision in ('same', 'different'):
        for role in ROLES:
            point = pair[role].get('target_px')
            if not (isinstance(point, list) and len(point) == 2 and all(type(value) is int for value in point)):
                raise ValueError('请先在两路原图上分别点选要比较的目标中心')
    return decision


def target_identity_summary(pairs):
    counts = dict.fromkeys((*TARGET_IDENTITY, 'unlabelled'), 0)
    rows = []
    for index, pair in enumerate(pairs):
        decision = target_identity(pair)
        reason = identity_review_reason(pair)
        category = 'needs_review' if reason else (decision or 'unlabelled')
        counts[category] = counts.get(category, 0) + 1
        if decision is not None:
            rows.append(dict(index=index, decision=decision, palm_frame=pair['palm']['frame'],
                             elbow_frame=pair['elbow']['frame']))
            if reason:
                rows[-1]['reason'] = reason
    return dict(counts=counts, rows=rows)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def read_review_input(path, recording):
    doc = read_json(path)
    if not isinstance(doc, dict) or not isinstance(doc.get('recording'), str) or not doc['recording'].strip():
        raise ValueError('输入 JSON 须注明对应的录像目录 recording')
    if (path.parent / doc['recording']).resolve() != recording.resolve():
        raise ValueError('输入文件的 recording 与当前录像不一致')
    return doc


def identity_prediction_index(doc, indices):
    if (not isinstance(doc.get('source'), str) or not doc['source'].strip()
            or not isinstance(doc.get('predictions'), list)):
        raise ValueError('预测须填写来源 source 和 predictions 列表')
    predictions = {}
    for row in doc['predictions']:
        if not isinstance(row, dict):
            raise ValueError('每条预测须为对象')
        key = tuple(row.get(f'{role}_frame') for role in ROLES)
        if any(type(frame) is not int or not 0 <= frame < len(indices[role])
               for frame, role in zip(key, ROLES)):
            raise ValueError('预测中的手心或手肘原录像帧号无效')
        if key in predictions:
            raise ValueError(f'预测重复指定原录像帧对 {key}')
        if 'decision' not in row or row['decision'] not in ('same', 'different', None):
            raise ValueError('预测 decision 须为 same、different 或 null')
        predictions[key] = row['decision']
    return predictions


def prediction_selection(row):
    """Read both selections from the prediction's original-frame evidence."""
    evidence = row.get('evidence')
    if not isinstance(evidence, dict):
        return {}
    selected = {}
    for role in ROLES:
        item = evidence.get(role)
        if not isinstance(item, dict) or 'region' not in item:
            continue
        region = item['region']
        if isinstance(region, list) and len(region) == 4 and all(type(value) is int for value in region):
            x1, y1, x2, y2 = region
            if 0 <= x1 < x2 and 0 <= y1 < y2:
                selected[role] = region
        elif region is None and item.get('reason') == 'unclear_target':
            selected[role] = None
    return selected


def identity_review_reason(pair, prediction=None, *, scoring=False):
    truth = target_identity(pair)
    if truth is None:
        return None
    if pair.get('identity_needs_review'):
        return 'selection_changed'
    selected = pair.get('marker_selection', {})
    confirmed = pair.get('identity_selection')
    if confirmed != selected and (selected or confirmed is not None):
        return 'human_selection_missing'
    if truth == 'insufficient' or not scoring:
        return None
    if confirmed != selected or any(role not in selected for role in ROLES):
        return 'human_selection_missing'
    if prediction is not None:
        evidence = prediction_selection(prediction)
        if any(role not in evidence for role in ROLES):
            return 'prediction_selection_missing'
        if evidence != selected:
            return 'prediction_selection_mismatch'
    return None


def score_identity_predictions(pairs, doc, indices):
    identity_prediction_index(doc, indices)
    predictions = {(row['palm_frame'], row['elbow_frame']): row for row in doc['predictions']}
    counts = dict.fromkeys(('correct', 'false_match', 'false_split', 'no_decision', 'insufficient', 'unlabelled',
                            'needs_review'), 0)
    rows = []
    evaluation_keys = set()
    same = different = 0
    for index, pair in enumerate(pairs):
        palm, elbow = (pair[role]['frame'] for role in ROLES)
        key = (palm, elbow)
        evaluation_keys.add(key)
        truth = target_identity(pair)
        prediction = predictions.get(key)
        guess = prediction['decision'] if prediction is not None else None
        reason = identity_review_reason(pair, prediction, scoring=True)
        same += truth == 'same' and reason is None
        different += truth == 'different' and reason is None
        if reason:
            outcome = 'needs_review'
        elif truth is None:
            outcome = 'unlabelled'
        elif truth == 'insufficient':
            outcome = 'insufficient'
        elif guess is None:
            outcome = 'no_decision'
        elif guess == truth:
            outcome = 'correct'
        else:
            outcome = 'false_match' if guess == 'same' else 'false_split'
        counts[outcome] += 1
        if outcome != 'correct' or prediction.get('evidence'):
            rows.append(dict(index=index, palm_frame=palm, elbow_frame=elbow, truth=truth,
                             prediction=guess, prediction_present=key in predictions, outcome=outcome))
            if reason:
                rows[-1]['reason'] = reason
    known = same + different
    denominators = dict(correct=known, false_match=different, false_split=same, no_decision=known,
                        insufficient=len(pairs), unlabelled=len(pairs), needs_review=len(pairs))
    report = dict(source=doc['source'], metrics={key: dict(count=count, total=denominators[key])
                                                for key, count in counts.items()}, rows=rows)
    # Coverage counts unique ordered frame pairs, while the metrics above count evaluation rows.
    matched = evaluation_keys & predictions.keys()
    report['coverage'] = dict(
        evaluation_pairs=len(evaluation_keys),
        prediction_rows=len(predictions),
        matched_pairs=len(matched),
        missing_pairs=len(evaluation_keys) - len(matched),
        matched_abstentions=sum(predictions[key]['decision'] is None for key in matched),
        unmatched_predictions=[dict(palm_frame=palm, elbow_frame=elbow)
                               for palm, elbow in predictions if (palm, elbow) not in evaluation_keys],
    )
    for field in ('version', 'dictionary', 'opencv_version'):
        if isinstance(doc.get(field), str):
            report[field] = doc[field]
    return report


def recording_setup(folder, *, validate_sources=True):
    if (folder/'session.json').is_file():
        settings = read_json(folder/'session.json')
        paths = {role: folder/role for role in ROLES}
    else:
        doc = read_json(folder/'trial.json')
        settings = next((e['data'] for e in reversed(trial_events(doc))
                         if e.get('kind') == 'capture_settings' and isinstance(e.get('data'), dict)), {})
        paths = trial_recording_paths(folder, doc)
    roles = settings.get('roles') or {}
    settings = {**settings, 'roles': {role: roles.get(role) or {} for role in ROLES}}
    if validate_sources:
        for role, options in settings['roles'].items():
            if options.get('source') not in (None, 'camera', 'video'):
                raise ValueError(f'{role} 缺少真实相机或导入录像的来源记录')
    return settings, paths


def frame_source(options, rows):
    source = options.get('source')
    if source in ('camera', 'video'):
        return source
    return next((row['source'] for row in rows if row.get('source') in ('camera', 'video')), None)


def index_frames(directory, role, source):
    with (directory / 'frames.jsonl').open(encoding='utf-8') as stream:
        rows = []
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError('需要 JSON 对象')
            except ValueError as exc:
                raise ValueError(f'{role} 时间索引第 {line_no} 行无效：{exc}') from exc
            rows.append(row)
    sources = {row['source'] for row in rows if row.get('source') in ('camera', 'video')}
    if (any(row.get('source') not in (None, 'camera', 'video') for row in rows)
            or len(sources) > 1 or source not in (None, 'camera', 'video')
            or (source is not None and sources - {source})):
        raise ValueError(f'{role} 逐帧来源与采集配置不一致')
    if not rows:
        raise ValueError(f'{role} 时间索引没有帧')
    stamps = []
    for i, row in enumerate(rows):
        if type(row.get('frame')) is not int or row['frame'] != i:
            raise ValueError(f'{role} 时间索引第 {i} 帧的帧号不连续')
        try:
            stamp = row.get('received_monotonic')
            finite_number(stamp, f'{role} 第 {i} 帧收帧时间')
        except OverflowError as exc:
            raise ValueError(f'{role} 第 {i} 帧收帧时间超出有效范围') from exc
        if stamps and stamps[-1] > stamp:
            raise ValueError(f'{role} 时间索引第 {i} 帧的收帧时间倒退')
        stamps.append(stamp)
    return rows, stamps


def open_recording(stack, directory, role):
    cap = cv2.VideoCapture(str(directory/'frames.avi'))
    stack.callback(cap.release)
    if not cap.isOpened():
        raise ValueError(f'{role} 录像无法打开')
    return cap


def read_frame(cap, role, meta):
    number = meta['frame']
    if not cap.set(cv2.CAP_PROP_POS_FRAMES, number):
        raise ValueError(f'{role} 无法定位到第 {number} 帧')
    ok, frame = cap.read()
    size = meta.get('image_size')
    if not ok or (size is not None and [frame.shape[1], frame.shape[0]] != size):
        raise ValueError(f'{role} 无法读取原尺寸第 {number} 帧')
    return frame


def frame_png(cap, role, meta):
    ok, png = cv2.imencode('.png', read_frame(cap, role, meta))
    if not ok:
        raise ValueError(f'{role} 无法编码第 {meta["frame"]} 帧的 PNG')
    return png.tobytes()


def pair_delta_ms(palm_stamp, elbow_stamp):
    # Compare the recorded decimal values before rounding for display.
    return abs(Fraction(str(palm_stamp)) - Fraction(str(elbow_stamp))) * 1000


def pair_within_window(delta_ms, window_ms):
    return delta_ms <= Fraction(str(window_ms))


def nearest_pairs(palm, elbow, numbers):
    for number in numbers:
        stamp = elbow[number]
        i = bisect_left(palm, stamp)
        # The predecessor may share its timestamp with an earlier original frame.
        earlier = bisect_left(palm, palm[i-1], 0, i) if i else 0
        later = min(i, len(palm)-1)
        nearest = min((earlier, later), key=lambda k: pair_delta_ms(palm[k], stamp))
        yield nearest, int(number)


def make_labels(folder, count, export_images=None):
    if count < 1:
        raise ValueError('抽样帧对数量须大于零')
    session, paths = recording_setup(folder)
    elbow_rows, elbow = index_frames(paths['elbow'], 'elbow', session['roles']['elbow'].get('source'))
    palm_rows, palm = index_frames(paths['palm'], 'palm', session['roles']['palm'].get('source'))
    numbers = np.linspace(0, len(elbow)-1, min(count, len(elbow)), dtype=int)
    pairs = [{'elbow': {'frame': e}, 'palm': {'frame': p}} for p, e in nearest_pairs(palm, elbow, numbers)]
    if export_images is not None:
        rows = {'palm': palm_rows, 'elbow': elbow_rows}
        directory = export_images.resolve()
        with ExitStack() as stack:
            readers = {r: open_recording(stack, paths[r], r) for r in ROLES}
            directory.mkdir(parents=True, exist_ok=False)
            for index, pair in enumerate(pairs, start=1):
                delta = pair_delta_ms(palm[pair['palm']['frame']], elbow[pair['elbow']['frame']])
                pair['delta_ms'] = float(round(delta, 3))
                for role in ROLES:
                    label = pair[role]
                    number = label['frame']
                    path = directory/f'pair_{index:04d}_{role}_frame_{number:06d}.png'
                    png = frame_png(readers[role], role, rows[role][number])
                    with path.open('xb') as stream:
                        stream.write(png)
                    label['image'] = str(path)
    return {'recording': str(folder.resolve()), 'pairs': pairs}


def distance(label, prediction, dimensions):
    if not isinstance(label, list) or len(label) != dimensions:
        raise ValueError(f'真值需要 {dimensions} 维坐标')
    reference = [finite_number(v, '真值坐标') for v in label]
    return math.dist(reference, prediction) if prediction is not None else None


def validate_fixed_frame(config):
    if not isinstance(config, dict):
        raise ValueError('请填写有效的固定手姿设置')
    name = config.get('frame')
    pose = config.get('pose')
    if not all(isinstance(v, str) and v.strip() for v in (name, pose)) or config.get('role') not in ROLES:
        raise ValueError('请注明实测参考系、固定姿态及观测角色')
    tolerance = finite_number(config.get('tolerance_mm'), '工作容差')
    if tolerance <= 0:
        raise ValueError('工作容差须大于零')
    return tolerance


def validate_fixed_reference(ref):
    if not isinstance(ref, dict) or ref.get('set') not in ('fit', 'check'):
        raise ValueError('请选择拟合点或独立检查点')
    distance(ref.get('point_mm'), None, 3)


def fixed_pose_fit(config, samples):
    """Fit a rigid transform for one manually fixed hand pose and score independent check points."""
    tolerance = validate_fixed_frame(config)
    role = {'palm': '手心', 'elbow': '手肘'}[config['role']]
    fit = [s for s in samples if s['set'] == 'fit']
    check = [s for s in samples if s['set'] == 'check']
    if len(fit) < 3:
        raise ValueError(f'{role}只有 {len(fit)} 个有效拟合位置，请补足至少三个非共线拟合点')
    if not check:
        raise ValueError(f'{role}缺少独立检查点，请在一个未用于拟合的位置另录并标注检查点')
    local = np.array([s['local'] for s in fit])
    measured = np.array([s['reference'] for s in fit])
    a, b = local-local.mean(axis=0), measured-measured.mean(axis=0)
    fit_frames = '、'.join(str(s['frame']) for s in fit)
    local_collinear = np.linalg.matrix_rank(a, tol=FIXED_POSITION_ATOL_MM) < 2
    if local_collinear or np.linalg.matrix_rank(b, tol=FIXED_POSITION_ATOL_MM) < 2:
        space = '掌部标记系观测' if local_collinear else '实体实测'
        raise ValueError(f'{role}原录像第 {fit_frames} 帧的{space}拟合点共线，请核对坐标或补录偏离该直线的拟合位置')
    for sample in check:
        for fitted in fit:
            if (sample['frame'] == fitted['frame']
                    or np.allclose(sample['reference'], fitted['reference'], rtol=0, atol=FIXED_POSITION_ATOL_MM)):
                raise ValueError(f"{role}原录像第 {sample['frame']} 帧的独立检查点与拟合帧第 {fitted['frame']} 帧重复"
                                 f"（拟合 XYZ：{fitted['reference']} mm），请改录另一个实测位置")
    u, _, vt = np.linalg.svd(a.T @ b)
    fix = np.diag([1., 1., np.sign(np.linalg.det(vt.T @ u.T))])
    rotation = vt.T @ fix @ u.T
    shift = measured.mean(axis=0) - rotation @ local.mean(axis=0)
    errors = [{**s, 'error_mm': float(np.linalg.norm(rotation @ s['local'] + shift - s['reference']))}
              for s in samples]
    maximum = max(row['error_mm'] for row in errors if row['set'] == 'check')
    return dict(frame=config['frame'], pose=config['pose'], role=config['role'], tolerance_mm=tolerance,
                from_frame='palm_marker', rotation=rotation.tolist(), translation_mm=shift.tolist(),
                max_check_error_mm=maximum, passed=maximum <= tolerance, points=errors)


def target_candidate_counts(pairs, frames, role):
    counts = dict(visible=[0, 0, 0], invisible=[0, 0, 0], unlabelled=0)
    for pair, row in zip(pairs, frames):
        label = pair[role]
        if 'target_px' not in label:
            counts['unlabelled'] += 1
            continue
        visibility = 'invisible' if label['target_px'] is None else 'visible'
        counts[visibility][min(row[role]['candidates'], 2)] += 1
    return counts


def scene_metrics(pairs, frames):
    """Summarize manually assigned scenes per role without inferring identity."""
    groups = {}
    for pair, frame in zip(pairs, frames):
        for role in ROLES:
            label = pair[role]
            scene = label.get('scene')
            if not isinstance(scene, str) or scene not in OBSERVATION_SCENES:
                scene = None
            group = groups.setdefault((role, scene), dict(role=role, scene=scene, samples=0, visible=0,
                                      invisible=0, unlabelled=0, misses=0, false_positive=0, multiple_visible=0))
            group['samples'] += 1
            candidates = frame[role]['candidates']
            if 'target_px' not in label:
                group['unlabelled'] += 1
            elif label['target_px'] is None:
                group['invisible'] += 1
                group['false_positive'] += int(candidates > 0)
            else:
                group['visible'] += 1
                group['misses'] += int(candidates == 0)
                group['multiple_visible'] += int(candidates > 1)
    return list(groups.values())


def score(folder, labels, predictions=None):
    session, paths = recording_setup(folder)
    window = finite_number(session.get('window_ms'), '配对时间窗')
    if window <= 0 or not isinstance(labels.get('pairs'), list) or not labels['pairs']:
        raise ValueError('需要正数配对时间窗及至少一个标注帧对')
    identity = target_identity_summary(labels['pairs'])
    output = []
    totals = {r: dict(labelled=0, visible=0, misses=0, false_positive=0, ambiguous=0) for r in ROLES}
    errors = {r: {} for r in ROLES}
    sources = {}
    geometry_issues = {}
    finger_metrics = {role: {finger: dict(invisible=0) for finger in FINGER_NAMES} for role in ROLES}
    fixed = labels.get('fixed_frame')
    if fixed is not None:
        validate_fixed_frame(fixed)
    fixed_points = {}
    fixed_missing = {}
    with ExitStack() as stack:
        readers, indices, geometry = {}, {}, {}
        worker = None
        for role in ROLES:
            opt = session['roles'][role]
            indices[role], _ = index_frames(paths[role], role, opt.get('source'))
            sources[role] = frame_source(opt, indices[role])
            readers[role] = open_recording(stack, paths[role], role)
            binding = opt.get('binding')
            if not binding:
                geometry_issues[role] = '录像未保存该路几何绑定'
            else:
                try:
                    geometry[role] = RoleGeometry(ROOT/'logs/object_grasp/calibration_sessions',
                                                  role, opt.get('camera'), binding, replay=True)
                except FileNotFoundError:
                    geometry_issues[role] = '找不到录像绑定的标定组或其审核记录'
                except (ValueError, KeyError, TypeError, AttributeError, cv2.error) as exc:
                    geometry_issues[role] = f'录像中的几何配置不可用：{exc}'
            if role in geometry:
                model = geometry[role]
                for finger in FINGER_NAMES:
                    if finger not in model.fingertips:
                        finger_metrics[role][finger]['configuration_issue'] = (
                            '未配置掌部与物体标签' if model.marker_ids is None else '未配置该手指的指尖标签'
                        )
            else:
                for metric in finger_metrics[role].values():
                    metric['configuration_issue'] = geometry_issues[role]
            if opt.get('detector') not in ('hsv', 'yolo'):
                raise ValueError(f'{role} 录像未记录有效的检测器配置，无法评分')
            if opt['detector'] == 'yolo' and worker is None:
                worker = YoloBridge()
                stack.callback(worker.close)
        for pair in labels['pairs']:
            stamps = {}
            row = {}
            for role in ROLES:
                label = pair[role]
                number = label['frame']
                if type(number) is not int or not 0 <= number < len(indices[role]):
                    raise ValueError(f'{role} 标注帧号越界')
                meta = indices[role][number]
                stamps[role] = meta['received_monotonic']
                frame = read_frame(readers[role], role, meta)
                opt = session['roles'][role]
                if opt['detector'] == 'hsv':
                    colour = opt.get('colour', 'green' if role == 'palm' else 'red')
                    candidates = detect(frame, colour)
                elif opt['detector'] == 'yolo':
                    candidates = worker.detect(frame, opt['target_class'])['candidates']
                else:
                    raise ValueError(f'{role} 检测器无法识别')
                target = candidates[0] if len(candidates) == 1 else {}
                pixel = target.get('center')
                model = geometry.get(role)
                frame_geometry_issue = None
                if model is not None and (frame.shape[1], frame.shape[0]) != model.size:
                    frame_geometry_issue = '原图分辨率与已审核标定不符'
                geo = model.measure(frame, pixel) if model is not None and not frame_geometry_issue else {}
                values = {}
                count = totals[role]
                if 'target_px' in label:
                    count['labelled'] += 1
                    count['ambiguous'] += int(len(candidates) > 1)
                    if label['target_px'] is None:
                        count['false_positive'] += int(pixel is not None)
                    else:
                        count['visible'] += 1
                        count['misses'] += int(pixel is None)
                        values['target_px'] = distance(label['target_px'], pixel, 2)
                if label.get('axis_deg') is not None:
                    axis = (target.get('shape') or {}).get('axis_deg')
                    truth = finite_number(label['axis_deg'], '轮廓长轴角度')
                    values['axis_deg'] = abs((truth-axis+90) % 180-90) if axis is not None else None
                finger_misses = {}
                for finger, xy in label.get('fingertips_px', {}).items():
                    metric = finger_metrics[role].get(finger)
                    if xy is None:
                        if metric is not None:
                            metric['invisible'] += 1
                        continue
                    point = geo.get('fingertips_px', {}).get(finger)
                    error = values[f'{finger}_px'] = distance(xy, point, 2)
                    if error is None and metric is not None:
                        finger_misses[finger] = (metric.get('configuration_issue') or frame_geometry_issue
                                                 or '未检出唯一指尖标签')
                if 'object_in_palm_mm' in label:
                    values['object_in_palm_mm'] = distance(label['object_in_palm_mm'], geo.get('object_in_palm_mm'), 3)
                if 'fixed_reference' in label:
                    ref = label['fixed_reference']
                    role_name = {'palm': '手心', 'elbow': '手肘'}[role]
                    where = f'{role_name}原录像第 {number} 帧'
                    if not fixed or role != fixed['role']:
                        raise ValueError(f'{where}的实测点与固定手姿观测角色不符，请更正或删除该点')
                    validate_fixed_reference(ref)
                    measured = ref.get('point_mm')
                    local = geo.get('object_in_palm_mm')
                    if local is None:
                        reason = geometry_issues.get(role) or frame_geometry_issue
                        if reason is None:
                            reason = ('几何绑定未配置掌部与物体标记' if model.marker_ids is None
                                      else '缺少掌部和物体标记的三维观测')
                        fixed_missing[number] = f'{where}：{reason}'
                    else:
                        sample = dict(frame=number, set=ref['set'], local=local, reference=measured)
                        previous = fixed_points.get(number)
                        if previous and (previous['set'], previous['reference']) != (ref['set'], measured):
                            if previous['set'] != ref['set']:
                                raise ValueError(f'{where}同时是拟合帧和独立检查帧，请换一个检查位置')
                            raise ValueError(f'{where}有多份不同的实测坐标，请更正该帧的记录')
                        fixed_points[number] = sample
                for name, value in values.items():
                    errors[role].setdefault(name, []).append(value)
                row[role] = dict(frame=number, candidates=len(candidates), pixel=pixel, errors=values,
                                 fingertip_misses=finger_misses)
            delta = pair_delta_ms(stamps['palm'], stamps['elbow'])
            row.update(delta_ms=float(round(delta, 3)), within_window=pair_within_window(delta, window))
            output.append(row)
    for role in ROLES:
        totals[role]['target_candidates'] = target_candidate_counts(labels['pairs'], output, role)
        totals[role]['errors'] = {}
        for name, values in errors[role].items():
            valid = [v for v in values if v is not None]
            totals[role]['errors'][name] = dict(labelled=len(values), measured=len(valid),
                    mean=sum(valid)/len(valid) if valid else None, maximum=max(valid, default=None))
        totals[role]['fingertips'] = finger_metrics[role]
        for finger, metric in finger_metrics[role].items():
            summary = totals[role]['errors'].get(f'{finger}_px', {})
            visible, measured = summary.get('labelled', 0), summary.get('measured', 0)
            metric.update(visible=visible, measured=measured, missed=visible-measured,
                          mean=summary.get('mean'), maximum=summary.get('maximum'))
    if fixed_missing:
        raise ValueError('；'.join(fixed_missing.values()) + '。请补齐该路标定与标签观测，或改用同时拍清两个标记的帧。')
    calibration = fixed_pose_fit(fixed, list(fixed_points.values())) if fixed is not None else None
    if predictions is None and calibration is None and not identity['rows'] and not any(
        totals[role]['labelled'] or errors[role] or any(m['invisible'] for m in finger_metrics[role].values())
        for role in ROLES
    ):
        raise ValueError('请先在抽样帧上填写人工真值')
    report = dict(recording=str(folder.resolve()), sources=sources, roles=session['roles'], window_ms=window,
                  pairs=len(output), within_window=sum(r['within_window'] for r in output), metrics=totals,
                  scenes=scene_metrics(labels['pairs'], output), fixed_frame=calibration,
                  target_identity=identity, frames=output)
    if predictions is not None:
        report['identity_predictions'] = score_identity_predictions(labels['pairs'], predictions, indices)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--prepare', type=Path, help='双路录像目录')
    mode.add_argument('--labels', type=Path, help='人工标注 JSON')
    parser.add_argument('--count', type=int, default=12)
    parser.add_argument('--export-images', type=Path, metavar='DIR', help='将抽样帧对的原尺寸 PNG 导出到新目录（仅配合 --prepare）')
    parser.add_argument('--predictions', type=Path, help='独立的双路身份预测 JSON（仅配合 --labels）')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.export_images is not None and args.prepare is None:
        parser.error('--export-images 只能配合 --prepare 使用')
    if args.predictions is not None and args.labels is None:
        parser.error('--predictions 只能配合 --labels 使用')
    if args.prepare:
        if args.export_images is not None and args.out.exists():
            parser.error('--out 须指定一个新的输出文件')
        result = make_labels(args.prepare, args.count, args.export_images)
    else:
        labels = read_json(args.labels)
        recording = args.labels.parent / labels['recording']
        predictions = read_review_input(args.predictions, recording) if args.predictions is not None else None
        result = score(recording, labels, predictions)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, allow_nan=False, indent=2)


if __name__ == '__main__':
    main()
