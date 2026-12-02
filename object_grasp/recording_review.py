"""File-only review of paired recordings and the scorer's ground-truth JSON."""
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4
import json
import os

from .core import axis_from_image_points
from .marker_identity import generate_predictions, valid_region
from .pose_replay import PoseReplay
from .recording_check import ROLE_NAMES, check_recording
from .role_geometry import FINGER_NAMES
from tools.score_grasp_recording import (
    OBSERVATION_SCENES, ROLES, TARGET_IDENTITY, frame_png, frame_source, index_frames, make_labels, open_recording,
    identity_prediction_index, identity_review_reason, pair_delta_ms, read_frame, read_json, read_review_input,
    recording_setup,
    scene_metrics, score, target_candidate_counts,
    target_identity, target_identity_summary, validate_fixed_frame, validate_fixed_reference,
)

ANNOTATION_FIELDS = ('target', 'axis', *FINGER_NAMES)


def valid_pixel(point, size):
    return (isinstance(point, list) and len(point) == 2
            and all(type(v) is int and 0 <= v < bound for v, bound in zip(point, size)))


def validate_pair_identity(pair, indices):
    if target_identity(pair) in ('same', 'different'):
        for role in ROLES:
            label = pair[role]
            number = label['frame']
            if not valid_pixel(label['target_px'], indices[role][number]['image_size']):
                raise ValueError(f'{ROLE_NAMES[role]}的核验点超出原录像第 {number} 帧，请重新点选目标中心')


def archive_identity(pair, previous):
    if 'target_identity' in previous:
        record = dict(decision=previous['target_identity'], selection=previous.get('identity_selection'),
                      target_px={role: previous[role].get('target_px') for role in ROLES})
        pair['identity_history'] = [*previous.get('identity_history', []), record]


def save_json(path, value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class RecordingReview:
    def __init__(self, folder):
        self.folder = folder
        self.lock = RLock()
        self.directory = None
        self.inspection = None
        self.evidence_paths = {}

    def _load(self, labels, recording):
        if not recording.is_dir() or not any((recording / name).is_file() for name in ('session.json', 'trial.json')):
            raise ValueError('找不到录像会话，请选择包含 session.json 或 trial.json 的完整目录')
        settings, paths = recording_setup(recording)
        indices = {}
        for role in ROLES:
            if not all((paths[role] / name).is_file() for name in ('frames.jsonl', 'frames.avi')):
                raise ValueError(f'{ROLE_NAMES[role]}缺少 frames.avi 或 frames.jsonl，请补齐原录像后重新打开')
            options = settings['roles'][role]
            rows, _ = index_frames(paths[role], ROLE_NAMES[role], options.get('source'))
            source = frame_source(options, rows)
            incomplete = [row for row in rows if row.get('image_size') is None]
            if incomplete:
                with ExitStack() as stack:
                    reader = open_recording(stack, paths[role], ROLE_NAMES[role])
                    frame = read_frame(reader, ROLE_NAMES[role], incomplete[0])
                size = [frame.shape[1], frame.shape[0]]
                for row in incomplete:
                    row['image_size'] = size
            for row in rows:
                row['source'] = source
            indices[role] = rows
        if not isinstance(labels.get('pairs'), list) or not labels['pairs']:
            raise ValueError('标签没有帧对，请选择有效的标签 JSON 或重新抽样')
        for pair in labels['pairs']:
            for role in ROLES:
                number = pair[role]['frame']
                if type(number) is not int or not 0 <= number < len(indices[role]):
                    raise ValueError(f'{ROLE_NAMES[role]}标签帧号越界，请核对标签对应的原录像')
            validate_pair_identity(pair, indices)
        return settings, paths, indices

    def _select(self, directory, labels, loaded, progress):
        self.directory = directory
        self.labels = labels
        self.settings, self.paths, self.indices = loaded
        self.progress = progress
        self._set_predictions(self._input('predictions'))
        source = self._input('dynamic_pose')
        self.pose_replay = PoseReplay(source, self.indices) if source is not None else None

    def _resume(self):
        if self.directory is not None or not (self.folder / 'last.json').is_file():
            return
        directory = self.folder / read_json(self.folder / 'last.json')['id']
        labels = read_json(directory / 'labels.json')
        progress = read_json(directory / 'progress.json')
        loaded = self._load(labels, Path(labels['recording']))
        # Earlier workbenches kept selections in progress.json without linking them to the decision.
        legacy_selections = progress.get('marker_selections', {})
        migrated = False
        for pair in labels['pairs']:
            palm, elbow = self._pair_numbers(pair)
            selected = legacy_selections.get(f'{palm}:{elbow}')
            if selected and 'marker_selection' not in pair:
                pair['marker_selection'] = selected
                migrated = True
        if migrated:
            save_json(directory / 'labels.json', labels)
        self._select(directory, labels, loaded, progress)

    def _save_progress(self, **changes):
        progress = {**self.progress, **changes}
        save_json(self.directory / 'progress.json', progress)
        self.progress = progress

    def _digest(self):
        digest = sha256((self.directory / 'labels.json').read_bytes())
        digest.update(b'\x00pair-window-v2\x00')
        if self.progress.get('predictions'):
            digest.update(b'\x00identity-selection-v1\x00')
            digest.update((self.directory / self.progress['predictions']).read_bytes())
        return digest.hexdigest()

    def _input(self, kind):
        name = self.progress.get(kind)
        return read_json(self.directory / name) if name else None

    def _set_predictions(self, doc):
        self.predictions = doc
        self.prediction_rows = {(row['palm_frame'], row['elbow_frame']): row
                                for row in doc['predictions']} if doc else {}

    def _pair_numbers(self, pair):
        return tuple(pair[role]['frame'] for role in ROLES)

    def _snapshot(self, include_report=False):
        if self.directory is None:
            return {'review': None}
        index, selected_role = self.progress['index'], self.progress['role']
        pair = self.labels['pairs'][index]
        numbers = self._pair_numbers(pair)
        selections = pair.get('marker_selection', {})
        prediction = self.prediction_rows.get(numbers)
        frames = {}
        for role in ROLES:
            label = pair[role]
            number = label['frame']
            metadata = self.indices[role][number]
            frames[role] = {
                'number': number,
                'source': metadata['source'],
                'size': metadata['image_size'],
                'image': f'/api/recording-review/image?id={self.directory.name}&index={index}&role={role}',
            }
            for key in ('target_px', 'axis_deg', 'axis_points_px', 'fixed_reference', 'scene'):
                if key in label:
                    frames[role][key] = label[key]
            frames[role]['fingertips_px'] = label.get('fingertips_px', {})
            if role in selections:
                frames[role]['marker_selection'] = selections[role]
        delta = pair_delta_ms(self.indices['palm'][frames['palm']['number']]['received_monotonic'],
                              self.indices['elbow'][frames['elbow']['number']]['received_monotonic'])
        number = frames[selected_role]['number']
        received = self.indices[selected_role][number]['received_monotonic']
        result = {'review': {
            'id': self.directory.name, 'recording': self.labels['recording'], 'index': index,
            'role': selected_role, 'field': self.progress.get('field', 'target'),
            'fingers': FINGER_NAMES, 'total': len(self.labels['pairs']), 'frames': frames,
            'delta_ms': float(round(delta, 3)), 'labels_path': str(self.directory / 'labels.json'),
            'window_ms': self.settings.get('window_ms'),
            'fixed_frame': self.labels.get('fixed_frame'), 'scenes': OBSERVATION_SCENES,
            'target_identity': pair.get('target_identity'), 'target_identity_options': TARGET_IDENTITY,
            'identity_review_reason': identity_review_reason(pair, prediction, scoring=self.predictions is not None),
            'identity_selection': pair.get('identity_selection'),
            'identity_history': pair.get('identity_history', []),
            'prediction_source': self.predictions['source'] if self.predictions is not None else None,
            'prediction_details': ({key: self.predictions.get(key) for key in ('version', 'dictionary', 'opencv_version')}
                                   if self.predictions is not None else None),
            'prediction_path': (str(self.directory / self.progress['predictions'])
                                if self.predictions is not None else None),
            'prediction_row': prediction,
            'dynamic_pose': (self.pose_replay.evaluate(selected_role, number, received)
                             if self.pose_replay is not None else None),
        }}
        if include_report:
            result['result'] = None
            if self.progress.get('digest') == self._digest():
                path = self.directory / self.progress['report']
                if path.is_file():
                    result['result'] = self._report(path, read_json(path))
        return result

    def _report(self, path, report):
        pairs, frames = self.labels['pairs'], report['frames']
        metrics = {}
        for role in ROLES:
            metrics[role] = dict(report['metrics'][role])
            if 'target_candidates' not in metrics[role]:
                metrics[role]['target_candidates'] = target_candidate_counts(pairs, frames, role)
        failures = []
        for index, (pair, row) in enumerate(zip(pairs, frames)):
            for role in ROLES:
                label = pair[role]
                frame = row[role]
                if 'target_px' in label:
                    candidates = frame['candidates']
                    reason = None
                    if label['target_px'] is None:
                        if candidates:
                            reason = '不可见却出现候选'
                    elif candidates == 0:
                        reason = '可见却无候选'
                    elif candidates > 1:
                        reason = '可见但有多个候选'
                    elif frame['pixel'] is None:
                        reason = '可见但候选缺少中心'
                    if reason:
                        failures.append(dict(index=index, role=role, frame=frame['frame'], reason=reason,
                                             detail=f'{candidates} 个候选'))
                for finger, detail in frame.get('fingertip_misses', {}).items():
                    failures.append(dict(index=index, role=role, frame=frame['frame'],
                                         finger=finger, reason='未测出', detail=detail))
                if 'axis_deg' in frame['errors'] and frame['errors']['axis_deg'] is None:
                    failures.append(dict(index=index, role=role, frame=frame['frame'],
                                         field='axis', reason='未测出', detail='算法未给出长轴方向'))
            if not row['within_window']:
                failures.append(dict(index=index, reason='配对超窗', delta_ms=row['delta_ms']))
        fixed = report.get('fixed_frame')
        if fixed:
            role = fixed['role']
            positions = {pair[role]['frame']: index for index, pair in enumerate(pairs)
                         if 'fixed_reference' in pair[role]}
            fixed = {**fixed, 'points': [
                {**point, 'index': positions.get(point['frame']), 'role': role} for point in fixed['points']
            ]}
        return {'path': str(path), 'metrics': metrics, 'pairs': report['pairs'],
                'within_window': report['within_window'], 'window_ms': report['window_ms'],
                'scenes': report['scenes'] if 'scenes' in report else scene_metrics(pairs, frames),
                'target_identity': (report['target_identity'] if 'target_identity' in report
                                    else target_identity_summary(pairs)),
                'identity_predictions': report.get('identity_predictions'),
                'fixed_frame': fixed, 'failures': failures}

    def _edit_fixed(self, action, args):
        labels = dict(self.labels)
        if action == 'fixed_frame':
            config = args.get('config')
            if config is not None:
                if not isinstance(config, dict):
                    raise ValueError('请填写有效的固定手姿设置')
                validate_fixed_frame(config)
            for pair in labels['pairs']:
                for role in ROLES:
                    if 'fixed_reference' in pair[role] and (config is None or role != config['role']):
                        raise ValueError(f"请先处理{ROLE_NAMES[role]}原录像第 {pair[role]['frame']} 帧的实测点，再更改观测角色或清除设置")
            if config is None:
                labels.pop('fixed_frame', None)
            else:
                labels['fixed_frame'] = {**(labels.get('fixed_frame') or {}), **config}
        else:
            index, role, frame = args.get('index'), args.get('role'), args.get('frame')
            if (type(index) is not int or index != self.progress['index'] or role not in ROLES
                    or role != self.progress['role'] or type(frame) is not int
                    or frame != labels['pairs'][index][role]['frame']):
                raise ValueError('当前画面已切换，请核对角色与原录像帧后重试')
            ref = args.get('reference')
            if ref is not None:
                if (labels.get('fixed_frame') or {}).get('role') != role:
                    raise ValueError('请先保存固定手姿设置，并切换到所选观测路')
                if not isinstance(ref, dict):
                    raise ValueError('请填写有效的固定手姿实测点')
                validate_fixed_reference(ref)
            pairs = list(labels['pairs'])
            # A nearest-neighbour palm frame can occur in multiple pairs.
            for i, pair in enumerate(pairs):
                if pair[role]['frame'] != frame:
                    continue
                row = dict(pair[role])
                if ref is None:
                    row.pop('fixed_reference', None)
                else:
                    row['fixed_reference'] = {**row.get('fixed_reference', {}), **ref}
                pairs[i] = {**pair, role: row}
            labels['pairs'] = pairs
        if labels != self.labels:
            save_json(self.directory / 'labels.json', labels)
            self.labels = labels
        return self._snapshot(include_report=True)

    def _recording_path(self, path):
        if not path.is_file() or path.name not in ('session.json', 'trial.json'):
            raise ValueError('请选择双路录像目录中的 session.json 或 trial.json 文件')
        return path

    def _start(self, action, args):
        path = Path(args.get('path') or '').resolve()
        if action == 'prepare':
            count = args.get('count')
            if type(count) is not int or not 1 <= count <= 1000:
                raise ValueError('请输入 1 到 1000 之间的抽样帧对数')
            recording = self._recording_path(path).parent
            if self.inspection and self.inspection['path'] == str(path) and not self.inspection['can_annotate']:
                raise ValueError('请先处理采后检查中列出的问题，再重新打开录像')
            labels = make_labels(recording, count)
        else:
            if not path.is_file() or path.suffix.lower() != '.json':
                raise ValueError('请选择已有的标签 JSON 文件')
            labels = read_json(path)
            recording = (path.parent / labels['recording']).resolve()
        loaded = self._load(labels, recording)
        # The copy can be scored by the CLI from its new location.
        labels['recording'] = str(recording)
        directory = self.folder / uuid4().hex
        directory.mkdir(parents=True)
        progress = {'index': 0, 'role': 'palm'}
        save_json(directory / 'labels.json', labels)
        save_json(directory / 'progress.json', progress)
        save_json(self.folder / 'last.json', {'id': directory.name})
        self._select(directory, labels, loaded, progress)
        return self._snapshot(include_report=True)

    def _save_prediction(self, doc, prefix):
        identity_prediction_index(doc, self.indices)
        name = f'{prefix}_{uuid4().hex}.json'
        save_json(self.directory / name, doc)
        self._save_progress(predictions=name)
        self._set_predictions(doc)

    def _select_marker_target(self, args):
        index, role = args.get('index'), args.get('role')
        if type(index) is not int or index != self.progress['index'] or role not in ROLES:
            raise ValueError('当前帧已切换，请查看原图后重新圈选')
        pair = self.labels['pairs'][index]
        number = pair[role]['frame']
        if args.get('frame') != number:
            raise ValueError('原录像帧已切换，请重新圈选')
        region = args.get('region')
        if region is not None and not valid_region(region, self.indices[role][number]['image_size']):
            raise ValueError('请在原图内标出矩形的两个不同角点')
        numbers = self._pair_numbers(pair)
        selected = pair.get('marker_selection', {})
        if role in selected and selected[role] == region:
            return self._snapshot(include_report=True)
        pairs = list(self.labels['pairs'])
        for i, original in enumerate(pairs):
            if self._pair_numbers(original) == numbers:
                updated = {**original, 'marker_selection': {**selected, role: region}}
                if 'target_identity' in updated:
                    updated['identity_needs_review'] = True
                pairs[i] = updated
        labels = {**self.labels, 'pairs': pairs}
        save_json(self.directory / 'labels.json', labels)
        self.labels = labels
        return self._snapshot(include_report=True)

    def dispatch(self, action, args):
        with self.lock:
            if action == 'inspect':
                path = self._recording_path(Path(args.get('path') or '').resolve())
                evidence_paths = {} if path.name == 'trial.json' else None
                self.inspection = check_recording(path, evidence_paths=evidence_paths)
                self.evidence_paths = evidence_paths or {}
                if evidence_paths is not None:
                    self.inspection['evidence_id'] = uuid4().hex
                return {'inspection': self.inspection}
            if action in ('prepare', 'import'):
                return self._start(action, args)
            self._resume()
            if action == 'resume':
                return self._snapshot(include_report=True)
            if self.directory is None or args.get('id') != self.directory.name:
                raise ValueError('请重新进入录像评测，打开要继续的录像或标签')
            if action == 'marker_target':
                return self._select_marker_target(args)
            if action == 'clear_predictions':
                if self.predictions is not None:
                    self._save_progress(predictions=None, report=None, digest=None)
                    self._set_predictions(None)
                return self._snapshot(include_report=True)
            if action == 'generate_predictions':
                selections = {f'{palm}:{elbow}': pair.get('marker_selection', {})
                              for pair in self.labels['pairs'] for palm, elbow in [self._pair_numbers(pair)]}
                doc = generate_predictions(
                    self.labels['recording'], map(self._pair_numbers, self.labels['pairs']),
                    selections, self.paths, self.indices,
                )
                self._save_prediction(doc, 'marker_predictions')
                return self._snapshot(include_report=True)
            if action in ('predictions', 'dynamic_pose'):
                path = Path(args.get('path') or '').resolve()
                recording = Path(self.labels['recording'])
                doc = read_review_input(path, recording)
                doc['recording'] = str(recording)
                if action == 'predictions':
                    self._save_prediction(doc, 'predictions')
                else:
                    pose_replay = PoseReplay(doc, self.indices)
                    name = f'dynamic_pose_{uuid4().hex}.json'
                    save_json(self.directory / name, doc)
                    self._save_progress(dynamic_pose=name)
                    self.pose_replay = pose_replay
                return self._snapshot(include_report=True)
            if action in ('fixed_frame', 'fixed_reference'):
                return self._edit_fixed(action, args)
            if action == 'target_identity':
                index = args.get('index')
                if type(index) is not int or index != self.progress['index']:
                    raise ValueError('当前帧已切换，请查看两路原图后重新核验')
                pairs = list(self.labels['pairs'])
                pair = dict(pairs[index])
                decision = args.get('decision')
                if decision is None:
                    pair.pop('target_identity', None)
                    pair.pop('identity_selection', None)
                else:
                    pair['target_identity'] = decision
                    validate_pair_identity(pair, self.indices)
                    selected = pair.get('marker_selection')
                    if selected:
                        pair['identity_selection'] = selected
                pair.pop('identity_needs_review', None)
                if pair != pairs[index]:
                    archive_identity(pair, pairs[index])
                    pairs[index] = pair
                    labels = {**self.labels, 'pairs': pairs}
                    save_json(self.directory / 'labels.json', labels)
                    self.labels = labels
                return self._snapshot(include_report=True)
            if action in ('position', 'label'):
                field = args.get('field', self.progress.get('field', 'target') if action == 'position' else 'target')
                if field not in ANNOTATION_FIELDS:
                    raise ValueError('无效标注项')
            if action == 'position':
                index, role = args.get('index'), args.get('role')
                if type(index) is not int or not 0 <= index < len(self.labels['pairs']) or role not in ROLES:
                    raise ValueError('无效帧对或角色')
                self._save_progress(index=index, role=role, field=field)
            elif action in ('label', 'scene'):
                index, role = args.get('index'), args.get('role')
                if type(index) is not int or index != self.progress['index'] or role not in ROLES:
                    raise ValueError('当前帧已切换，请查看原图后重新标注')
                original = self.labels['pairs'][index][role]
                label = dict(original)
                size = self.indices[role][label['frame']]['image_size']
                if action == 'scene':
                    if role != self.progress['role']:
                        raise ValueError('当前角色已切换，请重新查看原图')
                    scene = args.get('scene')
                    if scene is None:
                        label.pop('scene', None)
                    elif isinstance(scene, str) and scene in OBSERVATION_SCENES:
                        label['scene'] = scene
                    else:
                        raise ValueError('请选择有效的观测场景')
                    field = self.progress.get('field', 'target')
                elif field == 'axis':
                    if 'axis_points_px' in args:
                        points = args['axis_points_px']
                        if not (isinstance(points, list) and len(points) == 2
                                and all(valid_pixel(point, size) for point in points)):
                            raise ValueError('长轴需要原图范围内的两个像素点')
                        label['axis_deg'] = axis_from_image_points(*points)
                        label['axis_points_px'] = points
                    else:
                        label.pop('axis_deg', None)
                        label.pop('axis_points_px', None)
                else:
                    key = 'target_px' if field == 'target' else 'point'
                    point = args.get(key)
                    if point is not None and not valid_pixel(point, size):
                        raise ValueError('点选坐标超出原图，请在图像内点击')
                    if field == 'target':
                        if key in args:
                            label['target_px'] = point
                        else:
                            label.pop('target_px', None)
                    else:
                        fingers = dict(label.get('fingertips_px', {}))
                        if key in args:
                            fingers[field] = point
                        else:
                            fingers.pop(field, None)
                        if fingers:
                            label['fingertips_px'] = fingers
                        else:
                            label.pop('fingertips_px', None)
                if label != original:
                    pairs = list(self.labels['pairs'])
                    pair = {**pairs[index], role: label}
                    if action == 'label' and field == 'target' and pair.get('target_identity') in ('same', 'different'):
                        archive_identity(pair, pairs[index])
                        pair.pop('target_identity')
                        pair.pop('identity_selection', None)
                        pair.pop('identity_needs_review', None)
                    pairs[index] = pair
                    labels = {**self.labels, 'pairs': pairs}
                    save_json(self.directory / 'labels.json', labels)
                    self.labels = labels
                self._save_progress(role=role, field=field)
                return self._snapshot(include_report=True)
            elif action == 'score':
                report = score(Path(self.labels['recording']), self.labels, self.predictions)
                path = self.directory / f'report_{uuid4().hex}.json'
                save_json(path, report)
                self._save_progress(report=path.name, digest=self._digest())
                return self._snapshot(include_report=True)
            elif action == 'open':
                os.startfile(str(self.directory))
            elif action != 'save':
                raise ValueError('未知的录像评测操作')
            return self._snapshot()

    def image(self, identifier, index, role):
        with self.lock:
            if (self.directory is None or identifier != self.directory.name or role not in ROLES
                    or not 0 <= index < len(self.labels['pairs'])):
                raise ValueError('找不到该帧，请重新打开录像评测')
            number = self.labels['pairs'][index][role]['frame']
            return self.original_image(identifier, number, role)

    def original_image(self, identifier, number, role):
        with self.lock:
            if self.directory is None or identifier != self.directory.name or role not in ROLES:
                raise ValueError('找不到当前评测会话，请重新打开录像评测')
            name = ROLE_NAMES[role]
            if not 0 <= number < len(self.indices[role]):
                raise ValueError(f'{name}原录像第 {number} 帧超出时间索引范围')
            with ExitStack() as stack:
                reader = open_recording(stack, self.paths[role], name)
                return frame_png(reader, name, self.indices[role][number])

    def evidence_image(self, identifier, number, role):
        with self.lock:
            if (not self.inspection or identifier != self.inspection.get('evidence_id')
                    or role not in self.inspection['roles'] or role not in self.evidence_paths
                    or not 0 <= number < (self.inspection['roles'][role]['decoded_frames'] or 0)):
                raise ValueError('找不到该帧，请重新打开本次试验录像')
            folder = self.evidence_paths[role]
            if not (folder / 'frames.avi').is_file():
                raise ValueError('原视频已移走，请重新打开本次试验录像')
            with ExitStack() as stack:
                reader = open_recording(stack, folder, ROLE_NAMES[role])
                return frame_png(reader, ROLE_NAMES[role], {'frame': number})
