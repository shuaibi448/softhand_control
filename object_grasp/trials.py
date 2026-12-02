"""Physical trial records and empirical template selection from labelled trials."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
from stat import S_ISREG
from tempfile import NamedTemporaryFile
import time
import uuid
from zipfile import ZipFile

from .actions.machine import _atomic_write
from .capabilities import FINGERS

POLICIES = ('fixed', 'rule', 'llm')
RECORDING_ROLES = ('palm', 'elbow', 'single')
OUTCOMES = ('success', 'failure', 'unknown')
EXTERNAL_TIME_SCALES = {'s': 1, 'ms': 1000, 'us': 1000000, 'ns': 1000000000}
EXTERNAL_TIMESTAMP = re.compile(r'[+-]?[0-9]{1,24}(?:\.[0-9]{1,18})?(?:[eE][+-]?[0-9]{1,2})?')
EVALUATED_POLICIES = ('fixed', 'rule')
TRIAL_MODES = ('ordinary', 'holdout')
DECISION_FIELDS = ('object_id', 'condition', 'criterion')
DECISION_ID = re.compile(r'[0-9a-f]{32}')
DECISION_ID_ERROR = '判定编号须为 32 位小写十六进制（0-9、a-f），请核对编号或重新登记'
OBSERVATION_SETUP = ('role', 'camera', 'detector', 'target_id')
MIN_MATERIAL_OBJECTS = 2
MIN_MATERIAL_CLASSES = 2
MIN_TEMPLATE_SUCCESS_OBJECTS = 2


def external_timestamp(value):
    if type(value) in (int, float, str) and EXTERNAL_TIMESTAMP.fullmatch(str(value)):
        return Decimal(str(value))
    raise ValueError('timestamp 须为有限数值或十进制数字文本')


def trial_mode(args):
    mode = args.get('trial_mode', 'ordinary')
    if mode not in TRIAL_MODES:
        raise ValueError('请选择有效的实物试验模式')
    return mode


def _recorded_mode(doc):
    mode = doc.get('trial_mode')
    return mode if mode in TRIAL_MODES else None


def trial_events(doc):
    events = doc.get('events')
    return [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []


def trial_recording_paths(folder, doc):
    """Use recorded paths, with a role-directory fallback for relocated trial bundles."""
    recorded = {}
    for event in trial_events(doc):
        if event.get('kind') == 'recordings' and isinstance(event.get('data'), dict):
            recorded.update(event['data'])
    paths = {}
    observation = doc.get('observation')
    for role in RECORDING_ROLES:
        local = folder / role
        value = recorded.get(role)
        path = folder / value if isinstance(value, str) and value and '\0' not in value else local
        files = ('frames.avi', 'frames.jsonl', 'recording.json')
        same_trial_role = path.name == role and path.parent.name == (doc.get('id') or folder.name)
        if same_trial_role or (path != local and not (path / files[0]).is_file()
                               and any((local / name).is_file() for name in files)):
            path = local
        if (role == 'single' and not value and not any((path / name).is_file() for name in files)
                and not (isinstance(observation, dict) and observation.get('role') == role)):
            continue
        paths[role] = path
    return paths


def export_trial_record(snapshot, destination, trial_root):
    """Write a separate evidence index and the original saved trial fields."""
    trial, review = snapshot['trial'], snapshot['review']
    events = trial_events(trial)
    document = {
        'schema_version': 1,
        'trial_id': review['id'],
        'state': review['state'],
        'test_only': trial.get('test_only') is True,
        'execution': {
            'recorded_dispatches': sum(e.get('kind') == 'hand_play' for e in events),
            'recorded_arrivals': sum(e.get('kind') == 'position_confirmed' for e in events),
        },
        'operator_result': {
            'outcome': trial.get('state') if trial.get('state') in OUTCOMES else None,
            'dropped': trial.get('dropped'),
            'notes': trial.get('notes'),
        },
        'recording_evidence': {
            'roles': review['recordings'],
            'action_frame_alignment': None,
        },
        'trial': trial,
    }
    return write_new_trial_json(document, destination, trial_root)


def trial_export_destination(destination, trial_root, suffix):
    destination = Path(destination).resolve()
    if destination.is_relative_to(Path(trial_root).resolve()):
        raise ValueError('请选择试验库之外的保存位置')
    if destination.suffix.lower() != suffix:
        raise ValueError(f'请使用 {suffix} 文件名')
    return destination


def write_new_trial_json(document, destination, trial_root):
    destination = trial_export_destination(destination, trial_root, '.json')
    payload = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    try:
        stream = destination.open('x', encoding='utf-8')
    except FileExistsError as exc:
        raise ValueError('文件已存在，请换一个文件名；原文件未改动') from exc
    try:
        with stream:
            stream.write(payload)
    except OSError:
        destination.unlink(missing_ok=True)
        raise
    return destination


def _recording_revision(path):
    info = path.stat()
    if S_ISREG(info.st_mode):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


def export_trial_bundle(snapshot, destination, trial_root):
    """Package a finished trial with role-local recording paths for offline review."""
    destination = trial_export_destination(destination, trial_root, '.zip')
    trial, review = snapshot['trial'], snapshot['review']
    if review['state'] == 'running':
        raise ValueError('请先结束当前试验，再导出录像资料包')
    source = Path(review['path'])
    original = source.read_bytes()
    if json.loads(original) != trial:
        raise ValueError('原试验记录已变化，请重新导出')
    portable = dict(trial, id=review['id'])
    events = trial.get('events')
    if isinstance(events, list):
        portable['events'] = [
            dict(event, data={role: role for role in RECORDING_ROLES if role in event['data']},
                 external_roles=[role for role in RECORDING_ROLES if role in event['data']
                                 and (role in (event.get('external_roles') or ())
                                      or event['data'][role] not in (role, str(source.parent / role)))])
            if isinstance(event, dict) and event.get('kind') == 'recordings' and isinstance(event.get('data'), dict)
            else event for event in events
        ]
    manifest = dict(trial_id=review['id'], test_only=trial.get('test_only') is True,
                    state=review['state'], included=[], missing=[])
    exists_error = '文件已存在，请换一个文件名；原文件未改动'
    if destination.exists():
        raise ValueError(exists_error)
    recordings = []
    for role, folder in trial_recording_paths(source.parent, trial).items():
        for name in ('frames.avi', 'frames.jsonl', 'recording.json'):
            path, member = folder / name, f'{role}/{name}'
            try:
                revision = _recording_revision(path)
            except (FileNotFoundError, NotADirectoryError):
                revision = None
            if revision is None:
                manifest['missing'].append(member)
            else:
                recordings.append((path, member, revision))
                manifest['included'].append(member)

    stream = NamedTemporaryFile(dir=destination.parent, prefix='.trial-export-', suffix='.tmp', delete=False)
    pending = Path(stream.name)
    try:
        with stream, ZipFile(stream, 'w') as archive:
            archive.writestr('original_trial.json', original)
            archive.writestr('trial.json', json.dumps(portable, ensure_ascii=False, indent=2))
            for path, member, _ in recordings:
                try:
                    archive.write(path, member)
                except (FileNotFoundError, NotADirectoryError) as exc:
                    raise ValueError(f'导出失败：录像发生变化（{member}），请待写入结束后重试') from exc
            archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        for path, member, revision in recordings:
            try:
                unchanged = _recording_revision(path) == revision
            except (FileNotFoundError, NotADirectoryError):
                unchanged = False
            if not unchanged:
                raise ValueError(f'导出失败：录像发生变化（{member}），请待写入结束后重试')
        if source.read_bytes() != original:
            raise ValueError('导出时试验记录发生变化，请重新导出')
        try:
            # Windows rename already refuses to replace a target. POSIX rename does not.
            if os.name == 'nt':
                pending.rename(destination)
            else:
                os.link(pending, destination)
        except FileExistsError as exc:
            raise ValueError(exists_error) from exc
    finally:
        pending.unlink(missing_ok=True)
    return destination


def live_target(obs):
    support = obs.get('support_view')
    return (obs['fresh'] and obs['source'] == 'camera'
            and (support is None or support['source'] == 'camera' and support['frame_fresh']))


def field(args, name, required=True):
    value = args.get(name, '')
    if not isinstance(value, str) or len(value) > 240 or (required and not value.strip()):
        raise ValueError('请填写有效实验字段：' + name)
    return value.strip()


def material_candidate(records, obs, object_id, condition, reference_ids=None):
    """Conservative baseline on other labelled objects under the same acquisition conditions."""
    query = obs.get('appearance')
    if not query:
        return None
    by_material = defaultdict(dict)
    for d in records:
        known, ident = d['material'], d['object_id']
        ref = d['observation']
        if (known != '未知' and ident != object_id and d['condition'] == condition
                and d['state'] in ('success', 'failure', 'unknown') and ref.get('appearance')
                and (ref.get('role'), ref.get('detector')) == (obs.get('role'), obs.get('detector'))):
            by_material[known].setdefault(ident, (ref['appearance'], d.get('id')))
    if reference_ids is not None:
        reference_ids.extend(ident for items in by_material.values() for _, ident in items.values() if ident)
    if len(by_material) < MIN_MATERIAL_CLASSES:
        return None
    nearest = sorted((min(math.dist(query, sample) for sample, _ in items.values()), label)
                     for label, items in by_material.items())
    distance, label = nearest[0]
    samples = [sample for sample, _ in by_material[label].values()]
    if len(samples) < MIN_MATERIAL_OBJECTS or distance >= nearest[1][0]:
        return None
    radius = max(min(math.dist(v, w) for j, w in enumerate(samples) if i != j)
                 for i, v in enumerate(samples))
    if distance > radius:
        return None
    return label


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _numeric_vector(value, length):
    return (isinstance(value, (list, tuple)) and len(value) == length
            and all(type(n) in (int, float) and math.isfinite(n) for n in value))


def _observation_gaps(obs):
    if not isinstance(obs, dict):
        return ['起始观测']
    gaps = []
    if obs.get('fresh') is not True:
        gaps.append('保存时有效的目标观测')
    if obs.get('role') not in RECORDING_ROLES:
        gaps.append('观测角色')
    if not _text(obs.get('detector')):
        gaps.append('检测器')
    if not _numeric_vector(obs.get('appearance'), 6):
        gaps.append('外观特征')
    bbox = obs.get('bbox')
    if not _numeric_vector(bbox, 4) or min(bbox[2:]) <= 0:
        gaps.append('目标轮廓宽高')
    return gaps


def _recorded_execution(doc):
    template = doc.get('template')
    if not _text(template):
        return False
    for event in trial_events(doc):
        data = event.get('data')
        if not isinstance(data, dict):
            continue
        if ((event.get('kind') == 'hand_play' and data.get('name') == template)
                or (event.get('kind') == 'position_confirmed' and data.get('template') == template)):
            return True
    return False


def _matches_decision(trial, decision):
    proposal = decision.get('proposal')
    return (decision.get('status') == 'recommended' and isinstance(proposal, dict)
            and _text(proposal.get('template')) and trial.get('template') == proposal['template']
            and trial.get('trial_mode') == 'holdout' and trial.get('policy') == 'rule'
            and trial.get('rule_decision_id') == decision['id']
            and (trial.get('test_only') is True) == (decision.get('test_only') is True)
            and all(trial.get(key) == decision[key] for key in DECISION_FIELDS))


def _recorded_baseline(value):
    known_channels = {channel for spec in FINGERS.values() for channel in spec['channels']}
    return (isinstance(value, dict) and bool(value)
            and all(channel in known_channels and type(position) is int for channel, position in value.items()))


class Trials:
    test_only = False

    def __init__(self, root):
        self.root = Path(root)
        self.current = None
        self.started = None
        self.history_revision = 0
        self._history_view = ContextVar('trial_history_view', default=None)

    def _path(self, ident):
        if not isinstance(ident, str) or not re.fullmatch(r'\d{8}_\d{6}_[0-9a-f]{8}', ident):
            raise ValueError('试验编号无效')
        return self.root / ident / 'trial.json'

    def read(self, ident):
        return json.loads(self._path(ident).read_text(encoding='utf-8'))

    def review_state(self, doc):
        state = doc.get('state')
        current = self.current
        if state == 'running' and (not current or doc.get('id') != current['id']):
            return 'unfinished'
        return state

    def review(self, ident):
        path = self._path(ident)
        if not path.is_file():
            raise ValueError('找不到该编号的试验记录')
        doc = self.read(ident)
        if not isinstance(doc, dict) or doc.get('id') not in (None, ident):
            raise ValueError('试验文件与所选编号不一致')
        recordings = {}
        for role, folder in trial_recording_paths(path.parent, doc).items():
            files = {name: (folder / name).is_file()
                     for name in ('frames.avi', 'frames.jsonl', 'recording.json')}
            recordings[role] = {'path': str(folder), **files}
        return {'trial': doc, 'review': {'id': ident, 'state': self.review_state(doc), 'path': str(path),
                                        'recordings': recordings}}

    def _save(self, changes):
        doc = {**self.current, **changes}
        _atomic_write(self._path(doc['id']), doc)
        self.history_revision += 1
        self.current = doc
        return doc

    def _decision_path(self, ident):
        if not isinstance(ident, str) or not DECISION_ID.fullmatch(ident):
            raise ValueError(DECISION_ID_ERROR)
        return self.root / 'rule_decisions' / (ident + '.json')

    def _read_rule_decision(self, path):
        try:
            doc = json.loads(path.read_text(encoding='utf-8'))
        except json.JSONDecodeError as exc:
            raise ValueError(f'JSON 无法解析（第 {exc.lineno} 行，第 {exc.colno} 列）') from exc
        except UnicodeDecodeError as exc:
            raise ValueError('文件不是有效的 UTF-8 文本') from exc
        except RecursionError as exc:
            raise ValueError('JSON 嵌套过深，无法解析') from exc
        except OSError as exc:
            raise ValueError(f'无法读取文件（{exc.strerror or type(exc).__name__}）') from exc
        except ValueError as exc:
            raise ValueError(f'无法解析 JSON（{exc}）') from exc
        if not isinstance(doc, dict):
            raise ValueError('JSON 顶层须为判定对象')
        if not _text(doc.get('id')):
            raise ValueError('缺少或无效的必填字段：判定编号（id）')
        if doc['id'] != path.stem:
            raise ValueError('文件内编号与文件名不一致')
        if not DECISION_ID.fullmatch(doc['id']):
            raise ValueError(DECISION_ID_ERROR)
        required = {'object_id': '物体编号', 'condition': '摆位条件', 'criterion': '成功判据',
                    'created': '登记时间', 'status': '判定状态'}
        missing = [f'{name}（{key}）' for key, name in required.items() if not _text(doc.get(key))]
        if missing:
            raise ValueError('缺少或无效的必填字段：' + '、'.join(missing))
        if type(doc.get('test_only')) is not bool:
            raise ValueError('资料归属未记录或无效（test_only）')
        return doc

    def review_rule_decision(self, ident):
        path = self._decision_path(ident)
        if not path.is_file():
            raise ValueError('找不到该编号的正式判定')
        decision = self._read_rule_decision(path)
        linked = [trial for trial in self.records(for_review=True) if _matches_decision(trial, decision)]
        if len(linked) > 1:
            raise ValueError('同一正式判定对应多个试验，请核对原始记录')
        trial = linked[0] if linked else None
        return {'decision': decision, 'trial': (
            {'id': trial['id'], 'state': self.review_state(trial), 'has_execution': _recorded_execution(trial)}
            if trial else None)}

    def register_rule_decision(self, args, obs, hand):
        if trial_mode(args) != 'holdout' or args.get('policy') != 'rule':
            raise ValueError('请选择留出物体试验和规则选指')
        inputs = {key: field(args, key) for key in DECISION_FIELDS}
        ident = args.get('request_id')
        path = self._decision_path(ident)
        if path.is_file():
            doc = self._read_rule_decision(path)
            if any(doc[key] != val for key, val in inputs.items()):
                raise ValueError('本次登记编号已用于其他条件，请另开一次正式判定')
            return doc
        if self.current:
            raise ValueError('请先结束当前台架试验')
        gaps = _observation_gaps(obs)
        proposal = None
        reason = None
        if gaps or not live_target(obs) or obs.get('stable_seconds', 0) < .5:
            status = 'capture_invalid'
            reason = '采集问题：请打开实物相机并等待唯一目标稳定' + ('，缺少或无效：' + '、'.join(gaps) if gaps else '')
        elif (not hand.hand.connected or not _recorded_baseline(hand.hand.base) or not hand.poses):
            status = 'setup_invalid'
            reason = '准备未完成：请先连接控制器并核验本次基准和实测模板'
        else:
            proposal = self.recommend(args, obs, hand.poses, hand.hand.base)
            status = 'recommended' if proposal['template'] else 'refused'
            reason = proposal.get('reason')
        doc = dict(inputs, id=ident, created=datetime.now().astimezone().isoformat(), status=status,
                   test_only=self.test_only, proposal=proposal, reason=reason,
                   observation={key: obs.get(key) for key in (*OBSERVATION_SETUP, 'frame_sequence', 'stable_seconds',
                                                               'bbox', 'appearance')})
        if status == 'recommended':
            offsets = hand.poses[proposal['template']]
            doc.update(target_offsets=offsets, servo_baseline={key: hand.hand.base[key] for key in offsets})
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, doc)
        return doc

    def rule_decisions(self, *, read_issues=None):
        for path in sorted(self.root.glob('rule_decisions/*.json')):
            try:
                doc = self._read_rule_decision(path)
            except ValueError as exc:
                if read_issues is not None:
                    read_issues.append({'filename': path.name, 'reason': str(exc)})
            else:
                yield doc

    def _recommended_decision(self, ident):
        path = self._decision_path(ident)
        if not path.is_file():
            raise ValueError('找不到正式判定，请重新登记')
        doc = self._read_rule_decision(path)
        if doc['test_only'] is not self.test_only or doc['status'] != 'recommended':
            raise ValueError('该判定没有可执行建议，请重新登记')
        # The trial file is the sole source of the link, including after an interrupted start.
        if any(row.get('rule_decision_id') == ident for row in self.records(for_review=True)):
            raise ValueError('这次判定已关联一场试验，请登记下一次独立重复')
        return doc

    def save_rule_non_execution(self, args):
        reason = args.get('non_execution_reason')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 240:
            raise ValueError('请填写未执行原因（最多 240 字）')
        doc = self._recommended_decision(args.get('rule_decision_id'))
        reason = reason.strip()
        if doc.get('non_execution_reason') != reason:
            doc['non_execution_reason'] = reason
            _atomic_write(self._decision_path(doc['id']), doc)
        return doc

    def check_rule_decision(self, args, obs, hand):
        ident = args.get('rule_decision_id')
        doc = self._recommended_decision(ident)
        if doc.get('non_execution_reason'):
            raise ValueError('这次建议已记录为未执行，请登记下一次独立重复')
        if any(doc[key] != field(args, key) for key in DECISION_FIELDS):
            raise ValueError('物体、摆位或成功判据已改变，请重新登记')
        name = args.get('template')
        offsets = hand.poses.get(name)
        if (name != doc['proposal']['template'] or offsets != doc['target_offsets']
                or any(hand.hand.base.get(key) != val for key, val in doc['servo_baseline'].items())
                or any(obs.get(key) != doc['observation'].get(key) for key in OBSERVATION_SETUP)):
            raise ValueError('模板、控制器基准或观测条件已改变，请重新登记')
        return ident

    def start(self, args, obs, hand, *, proposal=None):
        if self.current and self.current['state'] == 'running':
            raise ValueError('请先结束当前台架试验')
        if not hand.hand.connected or hand.latched or hand.pending:
            raise ValueError('请连接并核验手部基准，等待上一动作完成')
        if not live_target(obs) or obs['stable_seconds'] < .5:
            raise ValueError('台架试验需要稳定的实物相机目标')
        name = field(args, 'template')
        if name not in hand.poses:
            raise ValueError('须选择本次连接已采集的手部模板')
        policy = args.get('policy')
        if policy not in POLICIES:
            raise ValueError('请选择试验策略')
        mode = trial_mode(args)
        if mode == 'holdout' and policy not in EVALUATED_POLICIES:
            raise ValueError('留出物体试验仅支持固定模板或规则选指')
        limit = args.get('retry_limit', 0)
        if type(limit) is not int or limit < 0:
            raise ValueError('重试上限须为非负整数')
        doc = {k: field(args, k) for k in ('object_id', 'condition', 'criterion')}
        doc.update(material=field(args, 'material', False) or '未知', template=name, policy=policy, trial_mode=mode,
                   id=datetime.now().strftime('%Y%m%d_%H%M%S_')+uuid.uuid4().hex[:8],
                   created=datetime.now().astimezone().isoformat(), state='running', retry_limit=limit,
                   execution='operator_assisted', observation=obs, connection=hand.connection_id,
                   servo_baseline=hand.hand.base.copy(),
                   target_offsets=hand.poses[name].copy(), pose_source=hand.pose_sources[name],
                   measured_endpoints=hand.pose_limits[name], events=[], tactile_available=False)
        if proposal is not None:
            doc['rule_recommendation'] = proposal
        if mode == 'holdout' and policy == 'rule':
            doc['rule_decision_id'] = self.check_rule_decision(args, obs, hand)
        if self.test_only:
            doc['test_only'] = True
        path = self._path(doc['id'])
        path.parent.mkdir(parents=True, exist_ok=False)
        doc['trial_start_monotonic'] = time.monotonic()
        _atomic_write(path, doc)
        self.current, self.started = doc, doc['trial_start_monotonic']
        self.history_revision += 1
        return doc

    def event(self, kind, data):
        if self.current and self.current['state'] == 'running':
            entry = {'kind': kind, 'elapsed_s': round(time.monotonic()-self.started, 3), 'data': data}
            self._save({'events': [*self.current['events'], entry]})

    def reobserve(self, ident, obs):
        trial = self.current
        if not trial or trial['id'] != ident:
            raise ValueError('请选择本次正在记录的试验')
        original = trial['observation']
        if (not live_target(obs) or obs['stable_seconds'] < .5 or
                any(obs.get(k) != original.get(k) for k in ('role','source','camera','stream_epoch','target_id'))):
            raise ValueError('须在相同采集条件下重新确认稳定的同一物体')
        event = dict(kind='operator_reobserved', elapsed_s=round(time.monotonic()-self.started, 3),
                     data={'previous_instance': trial.get('latest_observation', original)['instance'],
                           'observation': obs})
        self._save({'latest_observation': obs, 'events': [*trial['events'], event]})

    def validate_finish(self, outcome, retries, interventions=None, *, dropped=None):
        if not self.current or self.current['state'] != 'running':
            raise ValueError('当前没有台架试验')
        if outcome not in ('success', 'failure', 'unknown') or type(retries) is not int or retries < 0:
            raise ValueError('试验结果或重试次数无效')
        if interventions is not None and (type(interventions) is not int or interventions < 0):
            raise ValueError('人工介入次数须为非负整数，未知可留空')
        if dropped is not None and type(dropped) is not bool:
            raise ValueError('掉落情况须为未知、掉落或未掉落')
        if outcome == 'success' and not any(e['kind'] == 'position_confirmed' for e in self.current['events']):
            raise ValueError('本次试验缺少模板执行到位回读，请记录实际情况')

    def finish(self, outcome, notes='', dropped=None, retries=0, interventions=None):
        self.validate_finish(outcome, retries, interventions, dropped=dropped)
        attempts = sum(e['kind'] == 'hand_play' for e in self.current['events'])
        doc = self._save(dict(state=outcome, notes=notes, dropped=dropped,
                              retries=max(retries, attempts - 1), operator_reported_retries=retries,
                              operator_interventions=interventions, confirmed_command_count=attempts,
                              duration_s=round(time.monotonic()-self.started, 3)))
        self.current = None
        return doc

    @contextmanager
    def historical_evidence(self):
        """Read once, outside the command lock; nested rule checks use the same rows."""
        rows = list(self._record_files())
        token = self._history_view.set(rows)
        try:
            yield
        finally:
            self._history_view.reset(token)

    def records(self, *, for_review=False, read_issues=None):
        rows = self._history_view.get()
        if rows is None:
            rows = self._record_files(read_issues)
        for ident, doc in rows:
            if for_review:
                yield {**doc, 'id': ident}
            elif doc.get('id') == ident and doc.get('policy') in POLICIES and doc.get('test_only') is not True:
                yield doc

    def _record_files(self, read_issues=None):
        for path in sorted(self.root.glob('*/trial.json'), reverse=True):
            ident = path.parent.name
            try:
                doc = self.read(ident)
            except json.JSONDecodeError as exc:
                reason = f'JSON 无法解析（第 {exc.lineno} 行，第 {exc.colno} 列）'
            except UnicodeDecodeError:
                reason = '文件不是有效的 UTF-8 文本'
            except RecursionError:
                reason = 'JSON 嵌套过深，无法解析'
            except OSError as exc:
                reason = f'无法读取文件（{exc.strerror or type(exc).__name__}）'
            except ValueError as exc:
                reason = str(exc)
            else:
                if not isinstance(doc, dict):
                    reason = 'JSON 顶层须为试验对象'
                elif doc.get('id') not in (None, ident):
                    reason = '文件内编号与目录编号不一致'
                else:
                    yield ident, doc
                    continue
            if read_issues is not None:
                read_issues.append({'id': ident, 'reason': reason})

    @staticmethod
    def feedback_batch(args, *, earliest=None, latest=None):
        rows = args.get('samples')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
            raise ValueError('一次可附加 1 至 100 条样本')
        batch = {'time_base': 'seconds_since_trial_start'}
        if 'external_clock' in args:
            clock = args['external_clock']
            if not isinstance(clock, dict):
                raise ValueError('external_clock 须包含外部时钟编号 id 和时间单位 unit')
            clock_id, unit = field(clock, 'id'), clock.get('unit')
            if not isinstance(unit, str) or unit not in EXTERNAL_TIME_SCALES:
                raise ValueError('外部时钟时间单位不明，external_clock.unit 须为 s、ms、us 或 ns')
            batch['external_clock'] = {'id': clock_id, 'unit': unit}

        def finite_number(number):
            if type(number) not in (int, float):
                return False
            try:
                return math.isfinite(number)
            except OverflowError:
                return False

        last = None
        cleaned = []
        for index, row in enumerate(rows, start=1):
            sample = f'第 {index} 条样本'
            if not isinstance(row, dict):
                raise ValueError(f'{sample}须为对象')
            stamp = row.get('elapsed_s')
            if not finite_number(stamp):
                raise ValueError(f'{sample}的 elapsed_s 须为有限数值')
            if last is None and earliest is not None and stamp < earliest:
                raise ValueError(f'{sample}的 elapsed_s 早于上批末条样本的时间')
            if stamp < 0:
                raise ValueError(f'{sample}的 elapsed_s 须为非负数')
            if last is not None and stamp < last:
                raise ValueError(f'{sample}的 elapsed_s 小于上一条样本的时间')
            if latest is not None and stamp > latest:
                raise ValueError(f'{sample}的 elapsed_s 超出当前试验时长')
            value = row.get('value')
            if not finite_number(value):
                raise ValueError(f'{sample}的 value 须为有限数值')
            entry = dict(elapsed_s=stamp)
            for name in ('channel', 'unit'):
                try:
                    entry[name] = field(row, name)
                except ValueError:
                    raise ValueError(f'{sample}的 {name} 须为非空文本且不超过 240 字符') from None
            entry['value'] = value
            if 'timestamp' in row:
                try:
                    external_timestamp(row['timestamp'])
                except ValueError as exc:
                    raise ValueError(f'{sample}的 {exc}') from exc
                entry['timestamp'] = row['timestamp']
            cleaned.append(entry)
            last = stamp
        return dict(batch, source=field(args, 'source'), samples=cleaned)

    def attach_feedback(self, args):
        if not self.current or args.get('id') != self.current['id']:
            raise ValueError('请选择正在记录的本次试验')
        previous = [e for e in self.current['events'] if e['kind'] == 'external_feedback']
        last = previous[-1]['data']['samples'][-1]['elapsed_s'] if previous else None
        batch = self.feedback_batch(args, earliest=last, latest=time.monotonic() - self.started)
        self.event('external_feedback', batch)
        return {'samples_recorded': len(batch['samples']), 'id': self.current['id']}

    def report(self, *, comparison_scope=None):
        groups = defaultdict(lambda: dict(total=0, success=0, failure=0, unknown=0, dropped=0,
                                         retries=0, duration_s=0.))
        recent = []
        exclusions = []
        read_issues = [] if comparison_scope is None else None
        for doc in self.records(for_review=True, read_issues=read_issues):
            if comparison_scope is None and len(recent) < 30:
                row = {k: doc.get(k) for k in ('id', 'object_id', 'policy', 'template')}
                row.update(state=self.review_state(doc), test_only=doc.get('test_only') is True,
                           trial_mode=_recorded_mode(doc))
                recent.append(row)
            if (doc.get('test_only') is True) != (comparison_scope == 'test_only'):
                continue
            reasons = []
            if doc.get('policy') not in POLICIES:
                reasons.append('策略缺失或无效')
            if doc.get('state') not in OUTCOMES:
                reasons.append('试验尚未结束或结局无效')
            for field_name, label in (('object_id', '物体编号'), ('condition', '摆位'), ('criterion', '成功判据')):
                if not _text(doc.get(field_name)):
                    reasons.append(f'{label}缺失或无效')
            if reasons:
                exclusions.append({'id': doc['id'], 'reasons': reasons})
                continue
            dropped, retries, duration = (doc.get(k) for k in ('dropped', 'retries', 'duration_s'))
            if dropped is not None and type(dropped) is not bool:
                reasons.append('掉落记录无效')
            if retries is not None and (type(retries) is not int or retries < 0):
                reasons.append('重试次数无效')
            if duration is not None and (type(duration) not in (int, float) or not 0 <= duration < math.inf):
                reasons.append('耗时记录无效')
            if reasons:
                exclusions.append({'id': doc['id'], 'reasons': reasons})
                continue
            mode = _recorded_mode(doc)
            dispatches = doc.get('confirmed_command_count')
            verified_execution_required = mode == 'holdout' or (type(dispatches) is int and dispatches == 0)
            if mode == 'holdout' and doc['policy'] not in EVALUATED_POLICIES:
                reasons.append('留出试验只纳入固定模板或规则选指')
            elif verified_execution_required and not _recorded_execution(doc):
                reasons.append('留出试验缺少执行证据' if mode == 'holdout' else '缺少执行证据')
            if reasons:
                exclusions.append({'id': doc['id'], 'reasons': reasons})
                continue
            key = (doc['object_id'], doc['condition'], doc['criterion'], doc['policy'], mode)
            g = groups[key]
            if comparison_scope is not None:
                g.setdefault('ids', []).append(doc['id'])
            for metric, value in (('dropped', dropped), ('retries', retries), ('duration', duration)):
                coverage = metric + '_recorded'
                g[coverage] = g.get(coverage, 0) + int(value is not None)
            count = doc.get('operator_interventions')
            known = type(count) is int and count >= 0
            g['interventions_recorded'] = g.get('interventions_recorded', 0) + int(known)
            g['interventions'] = g.get('interventions', 0) + (count if known else 0)
            g['total'] += 1
            g[doc['state']] += 1
            if dropped is not None:
                g['dropped'] += int(dropped)
            if retries is not None:
                g['retries'] += retries
            if duration is not None:
                g['duration_s'] += duration
        rows = []
        for (object_id, condition, criterion, policy, mode), group in groups.items():
            n = group.get('duration_recorded', group['total'])
            row = dict(group, object_id=object_id, condition=condition, criterion=criterion,
                       policy=policy, trial_mode=mode, mean_duration_s=round(group['duration_s'] / n, 2) if n else None)
            for metric, coverage in (('duration_s', 'duration_recorded'), ('dropped', 'dropped_recorded'),
                                     ('retries', 'retries_recorded'), ('interventions', 'interventions_recorded')):
                if not group[coverage]:
                    row[metric] = None
            rows.append(row)
        if comparison_scope is not None:
            rows.sort(key=lambda r: (r['object_id'], r['condition'], r['criterion'], r['trial_mode'] or '',
                                     POLICIES.index(r['policy'])))
            return {'groups': rows, 'scope': comparison_scope, 'skipped': len(exclusions), 'exclusions': exclusions}
        return {'recent': recent, 'groups': rows, 'read_issues': read_issues}

    def recommend(self, args, obs, poses, baseline=None):
        """Recommend only a currently available pose with matching measured offsets and prior physical evidence."""
        if trial_mode(args) == 'holdout':
            inputs = {key: field(args, key) for key in ('object_id', 'condition', 'criterion')}
            gaps = _observation_gaps(obs)
            if gaps or not live_target(obs) or obs.get('stable_seconds', 0) < .5:
                reason = '需要当前稳定的实物相机观测' + ('，缺少或无效：' + '、'.join(gaps) if gaps else '')
            elif not _recorded_baseline(baseline) or not poses:
                reason = '请先连接控制器并核验本次基准和实测模板'
            else:
                references = self._holdout_references(inputs['object_id'], self.records())
                return self._holdout_proposal(inputs, obs, poses, self._same_setup(inputs, obs, references), baseline)
            return {'template': None, 'channels': [], 'fingers': [], 'reason': reason}
        return self._recommend(args, obs, poses, list(self.records()), baseline)

    def _recommend(self, args, obs, poses, records, baseline, *, held_out=False):
        object_id, condition, criterion = (field(args, key) for key in ('object_id', 'condition', 'criterion'))
        if not obs.get('fresh'):
            raise ValueError('需要新鲜目标')
        counts = defaultdict(lambda: [0, 0])
        materials = set()
        material_refs = [] if held_out else None
        candidate = material_candidate(records, obs, object_id, condition, material_refs)
        if baseline is not None:
            records = [d for d in records if (not held_out or _recorded_execution(d))
                       and all(d.get('servo_baseline', {}).get(k) == baseline.get(k)
                               for k in d['target_offsets'])]
        for d in records:
            if (d.get('object_id'), d.get('condition'), d.get('criterion')) != (object_id, condition, criterion):
                continue
            if d['state'] not in ('success', 'failure', 'unknown') or d['observation']['target_id'] != obs['target_id']:
                continue
            if d['template'] not in poses or poses[d['template']] != d['target_offsets']:
                continue
            counts[d['template']][1] += 1
            if d['state'] == 'success':
                counts[d['template']][0] += 1
            if d['material'] != '未知':
                materials.add(d['material'])
        basis = '外观材质候选及实测轮廓宽高比' if held_out else '同一物体及摆位'
        ranges = defaultdict(list)
        if not counts and candidate:
            basis = '外观材质候选及实测轮廓宽高比'
            bbox = obs.get('bbox')
            ratio = bbox[2]/bbox[3] if bbox and bbox[3] > 0 else None
            for d in records:
                name = d['template']
                other = d['observation'].get('bbox')
                if (d['material'] == candidate and d['condition'] == condition and d['criterion'] == criterion
                        and d['object_id'] != object_id and name in poses and poses[name] == d['target_offsets']
                        and other and other[3] > 0 and d['state'] in ('success','failure','unknown')):
                    ranges[name].append((other[2]/other[3], d['state'], d['object_id'], d.get('id')))
            for name, samples in ranges.items():
                passed = [r for r, state, _, _ in samples if state == 'success']
                if (ratio is not None and passed and min(passed) <= ratio <= max(passed)
                        and len({ident for _, state, ident, _ in samples if state == 'success'})
                        >= MIN_TEMPLATE_SUCCESS_OBJECTS):
                    counts[name] = [len(passed), len(samples)]
        eligible = [k for k in counts if counts[k][0]]
        best = max(eligible, key=lambda k: (counts[k][0]/counts[k][1], counts[k][1], k), default=None)
        proposal = {'template': best, 'channels': list(poses[best]) if best else [],
                    'evidence': dict(counts), 'labelled_material': next(iter(materials)) if len(materials)==1 else '未知',
                    'visual_material_candidate': candidate or '未知', 'source': basis}
        if held_out:
            proposal.update(material_reference_ids=material_refs,
                            template_reference_ids=[ident for _, _, _, ident in ranges[best] if ident] if best else [])
        return proposal

    def evaluation_objects(self):
        objects = defaultdict(int)
        for doc in self.records(for_review=True):
            if _text(doc.get('object_id')):
                objects[(doc['object_id'], doc.get('test_only') is True)] += 1
        decisions = defaultdict(int)
        read_issues = []
        for doc in self.rule_decisions(read_issues=read_issues):
            key = (doc['object_id'], doc.get('test_only') is True)
            decisions[key] += 1
        return {'objects': [dict(object_id=ident, test_only=test, count=objects[(ident, test)],
                                 decision_count=decisions[(ident, test)])
                            for ident, test in sorted(objects.keys() | decisions.keys(), key=lambda item: (item[1], item[0]))],
                'decision_read_issues': read_issues}

    def holdout_preparation(self, args):
        """List usable historical evidence before a target observation or hardware setup exists."""
        inputs = {key: field(args, key) for key in DECISION_FIELDS}
        references = self._holdout_references(inputs['object_id'], self.records())
        appearance, templates = defaultdict(list), defaultdict(list)
        used = {}
        for doc in references:
            if doc['condition'] != inputs['condition'] or doc['material'] == '未知':
                continue
            obs = doc['observation']
            group = (obs['role'], obs['detector'], doc['material'])
            row = {key: doc[key] for key in ('id', 'object_id')}
            appearance[group].append(row)
            used[row['id']] = row['object_id']
            offsets = tuple(sorted(doc['target_offsets'].items()))
            if (doc['criterion'] == inputs['criterion'] and doc['state'] == 'success'
                    and offsets and _recorded_execution(doc)):
                baseline = tuple((key, doc['servo_baseline'][key]) for key, _ in offsets)
                templates[(*group, doc['template'], baseline, offsets)].append(row)

        # Distinct objects are counted within the setup that can actually be compared.
        materials_by_setup = defaultdict(set)
        for role, detector, material in appearance:
            materials_by_setup[role, detector].add(material)
        setups_with_success = {key[:3] for key in templates}
        appearance_groups = []
        for (role, detector, material), rows in sorted(appearance.items()):
            count = len({row['object_id'] for row in rows})
            hints = []
            if count < MIN_MATERIAL_OBJECTS:
                hints.append('请换一个不同编号的同材质物体补采外观，同一物体重复采集不会补足数量。')
            if len(materials_by_setup[role, detector]) < MIN_MATERIAL_CLASSES:
                hints.append('请在相同摆位、相机角色和检测器下补采另一种已知材质作对照。')
            if templates and (role, detector, material) not in setups_with_success:
                hints.append('这一组已有外观资料，请用同材质物体实际执行已核验模板，并按所填判据记录成功。')
            appearance_groups.append(dict(role=role, detector=detector, material=material,
                                          object_count=count, trials=rows, hints=hints))

        template_groups = []
        for (role, detector, material, template, baseline, offsets), rows in sorted(templates.items()):
            count = len({row['object_id'] for row in rows})
            hint = ('请换一个不同编号的同材质物体，用相同模板、控制器基准和偏移在同一摆位实际执行，'
                    '按同一判据记录成功。' if count < MIN_TEMPLATE_SUCCESS_OBJECTS else None)
            template_groups.append(dict(role=role, detector=detector, material=material, template=template,
                                        baseline=dict(baseline), offsets=dict(offsets),
                                        object_count=count, trials=rows, hint=hint))
        return dict(**inputs, reference_count=len(used), object_count=len(set(used.values())),
                    appearance=appearance_groups, templates=template_groups)

    def evaluate_holdout(self, args):
        """Replay starting observations using only other objects within the chosen data scope."""
        ident = field(args, 'object_id')
        test_only = args.get('test_only') is True
        records = [doc for doc in self.records(for_review=True) if (doc.get('test_only') is True) == test_only]
        selected = [doc for doc in records if _text(doc.get('object_id')) and doc['object_id'].strip() == ident]
        decisions = [doc for doc in self.rule_decisions()
                     if doc['object_id'] == ident and (doc.get('test_only') is True) == test_only]
        if not selected and not decisions:
            raise ValueError('找不到该物体在所选资料范围内的历史记录')
        references = self._holdout_references(ident, records)
        replay = [self._replay_holdout(doc, references) for doc in selected]
        groups, decision_groups = {}, {}

        def field_group(condition, criterion):
            return decision_groups.setdefault((condition, criterion),
                                              dict(executed=dict(success=0, total=0, ids=[]), decisions=[]))

        for doc in selected:
            state = self.review_state(doc)
            condition, criterion, policy = (doc.get(key) for key in ('condition', 'criterion', 'policy'))
            if (not _text(condition) or not _text(criterion) or policy not in EVALUATED_POLICIES
                    or not _recorded_execution(doc)):
                continue
            mode = _recorded_mode(doc)
            if mode == 'holdout':
                executed = field_group(condition, criterion)['executed']
                if policy == 'rule':
                    executed['ids'].append(doc['id'])
                    executed['total'] += 1
                    executed['success'] += int(state == 'success')
            if state == 'running':
                continue
            group = groups.setdefault((condition, criterion, mode), {
                key: dict(total=0, success=0, unknown=0, dropped=0, drop_unknown=0, ids=[])
                for key in EVALUATED_POLICIES})
            side = group[policy]
            side['ids'].append(doc['id'])
            side['total'] += 1
            side['success'] += int(state == 'success')
            side['unknown'] += int(state not in ('success', 'failure'))
            side['dropped'] += int(doc.get('dropped') is True)
            side['drop_unknown'] += int(type(doc.get('dropped')) is not bool)
        linked_by_number = defaultdict(list)
        for doc in selected:
            if _text(doc.get('rule_decision_id')):
                linked_by_number[doc['rule_decision_id']].append(doc)
        for decision in sorted(decisions, key=lambda doc: doc['created'], reverse=True):
            linked = [doc for doc in linked_by_number[decision['id']] if _matches_decision(doc, decision)]
            trial = linked[0] if len(linked) == 1 else None
            row = dict(decision, trial_id=trial['id'] if trial else None,
                       trial_link_conflict=len(linked) > 1,
                       trial_state=self.review_state(trial) if trial and _recorded_execution(trial) else None)
            group = field_group(decision['condition'], decision['criterion'])
            group['decisions'].append(row)
        return {'object_id': ident, 'test_only': test_only, 'replay': replay,
                'field_rule': [dict(condition=condition, criterion=criterion,
                                    refused=sum(row['status'] == 'refused' for row in group['decisions']),
                                    valid=sum(row['status'] in ('refused', 'recommended') for row in group['decisions']),
                                    **group) for (condition, criterion), group in decision_groups.items()],
                'comparison': [dict(condition=condition, criterion=criterion, trial_mode=mode, **sides)
                               for (condition, criterion, mode), sides in groups.items()]}

    @staticmethod
    def _holdout_references(ident, records):
        references = []
        for doc in records:
            if (doc.get('policy') not in POLICIES or doc.get('state') not in OUTCOMES
                    or not all(_text(doc.get(key)) for key in ('object_id', 'condition', 'criterion', 'material'))
                    or doc['object_id'].strip() == ident or _observation_gaps(doc.get('observation'))):
                continue
            baseline, offsets = doc.get('servo_baseline'), doc.get('target_offsets')
            # Material evidence is useful even if an old record lacks template measurements.
            valid_pose = (_text(doc.get('template')) and _recorded_baseline(baseline)
                          and _recorded_baseline(offsets) and offsets.keys() <= baseline.keys())
            references.append({**doc, 'object_id': doc['object_id'].strip(),
                               'template': doc['template'] if valid_pose else None,
                               'servo_baseline': baseline if valid_pose else {},
                               'target_offsets': offsets if valid_pose else {}})
        return references

    @staticmethod
    def _same_setup(inputs, obs, references):
        return [ref for ref in references if ref['condition'] == inputs['condition']
                and (ref['observation']['role'], ref['observation']['detector']) == (obs['role'], obs['detector'])]

    def _holdout_proposal(self, inputs, obs, poses, references, baseline):
        proposal = self._recommend(inputs, obs, poses, references, baseline, held_out=True)
        proposal['fingers'] = [spec['zh'] for spec in FINGERS.values()
                               if set(spec['channels']).intersection(proposal['channels'])]
        reason = None
        if not references:
            reason = '排除该物体全部历史后，没有其他物体在相同摆位、相机角色和检测器下的有效观测'
        elif proposal['visual_material_candidate'] == '未知':
            reason = '其他物体的外观证据不足，无法确定材质候选'
        elif not poses:
            reason = '缺少同判据、基准相符且偏移一致的其他物体实测模板'
        elif not proposal['template']:
            reason = '同材质候选下缺少至少两个其他物体的相符成功记录，或当前轮廓宽高比超出成功样本范围'
        return dict(proposal, reason=reason)

    def _replay_holdout(self, doc, references):
        obs, baseline = doc.get('observation'), doc.get('servo_baseline')
        gaps = [label for key, label in (('condition', '摆位条件'), ('criterion', '成功判据'))
                if not _text(doc.get(key)) or len(doc[key]) > 240]
        gaps += _observation_gaps(obs)
        if not _recorded_baseline(baseline):
            gaps.append('控制器基准')
        row = {key: doc.get(key) if _text(doc.get(key)) else None
               for key in ('id', 'condition', 'criterion', 'material', 'template', 'policy')}
        row.update(state=self.review_state(doc), dropped=doc.get('dropped'), gaps=gaps, trial_mode=_recorded_mode(doc),
                   role=obs.get('role') if isinstance(obs, dict) and obs.get('role') in RECORDING_ROLES else None,
                   proposal=None, reason=None)
        if gaps:
            return row
        # Build the offline template catalogue from other objects' saved, compatible offsets.
        same_setup = self._same_setup(doc, obs, references)
        variants = defaultdict(set)
        for ref in same_setup:
            offsets = ref['target_offsets']
            if (offsets and ref['criterion'] == doc['criterion'] and _recorded_execution(ref)
                    and all(ref['servo_baseline'][key] == baseline.get(key) for key in offsets)):
                variants[ref['template']].add(tuple(sorted(offsets.items())))
        poses = {name: dict(next(iter(values))) for name, values in variants.items() if len(values) == 1}
        inputs = {key: field(doc, key) for key in ('object_id', 'condition', 'criterion')}
        proposal = self._holdout_proposal(inputs, obs, poses, same_setup, baseline)
        row['proposal'] = proposal
        row['reason'] = proposal['reason']
        return row
