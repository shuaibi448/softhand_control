"""Review explicitly annotated grasp stages without issuing device commands."""
from base64 import b64encode
from contextlib import ExitStack
from decimal import Decimal, localcontext
from fractions import Fraction
import json
from math import isclose
from pathlib import Path
import re
from shutil import copyfile
from tempfile import mkdtemp

from tools.score_grasp_recording import frame_png, index_frames, open_recording, read_json

from .core import finite_number
from .pose_replay import RECORDING_CLOCK
from .recording_check import ROLE_NAMES
from .actions.machine import _atomic_write
from .trials import EXTERNAL_TIME_SCALES, OUTCOMES, Trials, external_timestamp, field, trial_events


STAGES = (
    ('approach', '接近', {'aligned': '接近到位'}),
    ('grasp', '抓持', {'contact': '接触'}),
    ('recheck', '复查', {'hold_confirmed': '抓持稳定'}),
    ('lift', '提起', {'lift_off': '物体离开支撑面'}),
    ('place', '放置', {'supported': '物体已受支撑', 'release': '释放'}),
)
STAGE_NAMES = {key: name for key, name, _ in STAGES}
TIME_BASE = 'seconds_since_trial_start'


def replay_grasp(doc):
    if not isinstance(doc, dict) or doc.get('test_only') is not True:
        raise ValueError('请选择明确标记 test_only 为 true 的抓取流程样例')
    source = doc.get('source')
    if not isinstance(source, str) or not source.strip():
        raise ValueError('缺少标注来源 source')
    if doc.get('time_base') != TIME_BASE:
        raise ValueError('缺少可用的时间基准 time_base，须为 seconds_since_trial_start')
    events = doc.get('events')
    if not isinstance(events, list):
        raise ValueError('抓取流程样例缺少 events 列表')

    rows = []
    last_time = 0

    def stopped(row, reason):
        rows.append(dict(row, decision='停止', reason=reason))
        return dict(source=source, rows=rows, complete=False)

    for index, event in enumerate(events, start=1):
        expected, name, required = STAGES[index - 1] if index <= len(STAGES) else (None, '流程结束后', {})
        row = dict(stage=name, event_number=index, elapsed_s=None, evidence=[])
        prefix = f'第 {index} 条事件'
        if not isinstance(event, dict):
            return stopped(row, f'{prefix}须为对象')
        try:
            stamp = finite_number(event.get('elapsed_s'), f'{prefix}的 elapsed_s ')
        except (ValueError, OverflowError):
            return stopped(row, f'{prefix}的 elapsed_s 须为有限数值')
        row['elapsed_s'] = stamp
        if stamp < 0:
            return stopped(row, f'{prefix}的 elapsed_s 须为非负数')
        if stamp < last_time:
            return stopped(row, f'{prefix}时间早于上一条事件')
        last_time = stamp

        kind, data = event.get('kind'), event.get('data')
        if not isinstance(data, dict):
            return stopped(row, f'{prefix}缺少 data 对象')
        if kind == 'grasp_stop':
            reason = data.get('reason')
            if not isinstance(reason, str) or not reason.strip():
                return stopped(row, f'{prefix}已标注停止，但缺少停止原因 data.reason')
            row['evidence'] = [{'label': '停止标注', 'text': reason}]
            return stopped(row, f'{prefix}记录停止：{reason}')
        if kind != 'grasp_stage':
            return stopped(row, f'{prefix}类型异常，应为 grasp_stage 或阶段中的 grasp_stop')
        actual = data.get('stage')
        if expected is None or actual != expected:
            actual_name = STAGE_NAMES.get(actual, actual) if isinstance(actual, str) else '未记录'
            reason = f'应为「{name}」，实际为「{actual_name}」' if expected else f'放置后又记录「{actual_name}」'
            return stopped(row, f'{prefix}阶段乱序：{reason}')
        evidence = data.get('evidence')
        if not isinstance(evidence, dict):
            evidence = {}
        missing = []
        for key, label in required.items():
            annotation = evidence.get(key)
            if isinstance(annotation, str) and annotation.strip():
                row['evidence'].append({'label': label, 'text': annotation})
            else:
                missing.append(f'{label}（{key}）')
        if missing:
            return stopped(row, f'{prefix}缺少「{name}」必要证据：' + '、'.join(missing))
        decision = '继续'
        if index < len(STAGES):
            reason = f'「{name}」必要证据齐全，可回看「{STAGES[index][1]}」'
        elif index < len(events):
            reason = '放置证据齐全，文件仍有后续事件待检查'
        else:
            decision, reason = '完成', '放置证据齐全，五步回放完成'
        rows.append(dict(row, decision=decision, reason=reason))

    if len(rows) < len(STAGES):
        _, name, required = STAGES[len(rows)]
        missing = '、'.join(f'{label}（{key}）' for key, label in required.items())
        return stopped(dict(stage=name, event_number=None, elapsed_s=None, evidence=[]),
                       f'文件已结束，缺少「{name}」事件及必要证据：{missing}')
    return dict(source=source, rows=rows, complete=True)


def _number(value, label):
    try:
        return finite_number(value, label)
    except OverflowError as exc:
        raise ValueError(f'{label}超出有效范围') from exc


def _check_time(elapsed, event_time, reference):
    tolerance = reference.get('max_delta_s')
    _number(tolerance, '允许时间差 max_delta_s ')
    if tolerance < 0 or elapsed < 0:
        raise ValueError('换算时间和允许时间差须为非负秒数')
    # Compare the recorded decimal timestamps before converting for display.
    delta = abs(elapsed - Fraction(str(event_time)))
    if delta > Fraction(str(tolerance)):
        raise ValueError(f'与标注相差 {float(delta):.6g} 秒，超过允许的 {tolerance:.6g} 秒')
    return float(delta)


def _manual_clock(reference):
    clock = reference.get('clock_relation')
    if (not isinstance(clock, dict) or clock.get('from_clock') != RECORDING_CLOCK
            or clock.get('to_clock') != TIME_BASE or not isinstance(clock.get('source'), str)
            or not clock['source'].strip() or clock.get('offset_s') is None):
        raise ValueError('缺少对时依据，须记录该路收帧时钟到试验起点的偏移及来源')
    _number(clock['offset_s'], '时钟偏移（秒）')
    return clock['offset_s'], clock['source']


def _camera_frame(folder, trial, events, role, number):
    local = folder / role
    recording = next((event for event in reversed(events)
                      if event.get('kind') == 'recordings' and isinstance(event.get('data'), dict)
                      and role in event['data']), None)
    if recording is None:
        raise ValueError('试验记录缺少该路录像')
    link = recording['data'][role]
    external = recording.get('external_roles', [])
    if not isinstance(external, list) or role in external or (
            not isinstance(link, str) or (link != role and Path(link) != local)):
        raise ValueError('该路录像路径无法证明属于所选试验：录像来自外部会话或引用路径不一致')
    for name in ('frames.avi', 'frames.jsonl'):
        path = local / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f'同场资料缺少可用的 {role}/{name}')
    label = ROLE_NAMES[role]
    rows, stamps = index_frames(local, label, None)
    if type(number) is not int or not 0 <= number < len(rows):
        raise ValueError('引用的原帧号无效或超出时间索引')
    row = rows[number]
    trial_id = trial['id']
    if 'trial_id' in row or 'trial_role' in row:
        if row.get('trial_id') != trial_id:
            raise ValueError(f'原帧 {number} 为跨试验引用：帧属于 {row.get("trial_id")}，所选试验为 {trial_id}')
        if row.get('trial_role') != role:
            raise ValueError(f'原帧 {number} 的录像角色与所选角色不一致')
    return local, row, stamps[number]


def _frame_image(local, role, row):
    label = ROLE_NAMES[role]
    with ExitStack() as stack:
        image = frame_png(open_recording(stack, local, label), label, row)
    return 'data:image/png;base64,' + b64encode(image).decode('ascii')


def _original_frame(folder, trial, events, role, reference, event_time):
    if not isinstance(reference, dict):
        raise ValueError('缺少该路原帧引用')
    number = reference.get('frame')
    local, row, received = _camera_frame(folder, trial, events, role, number)
    trial_id = trial['id']
    if 'trial_start_monotonic' in trial:
        if row.get('source') != 'camera' or row.get('trial_id') != trial_id or row.get('trial_role') != role:
            raise ValueError(f'原帧 {number} 缺少同场本机相机收帧的记录依据')
        started = trial['trial_start_monotonic']
        _number(started, '试验本机 monotonic 起点 ')
        if received < started:
            raise ValueError(f'原帧 {number} 的收帧时间早于试验起点 {started:.12g} 秒')
        if 'clock_relation' in reference:
            offset, _ = _manual_clock(reference)
            if not isclose(offset, -started, rel_tol=0, abs_tol=1e-6):
                raise ValueError(f'原帧 {number} 的旧标注偏移与保存的试验起点冲突')
        elapsed = Fraction(str(received)) - Fraction(str(started))
        clock_source = f'本机 monotonic 收帧时间减去试验保存的起点（{started!r} 秒）'
    else:
        offset, clock_source = _manual_clock(reference)
        elapsed = Fraction(str(received)) + Fraction(str(offset))
    try:
        elapsed_s = float(elapsed)
    except OverflowError as exc:
        raise ValueError('换算的试验相对时间超出有效范围') from exc
    delta = _check_time(elapsed, event_time, reference)
    return dict(trial_id=trial_id, role=role, frame=number, received_s=received,
                elapsed_s=elapsed_s, delta_s=delta, clock_source=clock_source,
                image=_frame_image(local, role, row))


def _feedback_record(events, reference):
    if not isinstance(reference, dict):
        raise ValueError('缺少外部反馈样本引用')
    event_number, number = reference.get('event_number'), reference.get('sample_number')
    if not isinstance(events, list) or type(event_number) is not int or not 1 <= event_number <= len(events):
        raise ValueError('外部反馈事件编号无效或不存在')
    event = events[event_number - 1]
    batch = event.get('data') if isinstance(event, dict) and event.get('kind') == 'external_feedback' else None
    if not isinstance(batch, dict):
        raise ValueError(f'试验第 {event_number} 条事件没有外部反馈批次')
    samples = batch.get('samples')
    if not isinstance(samples, list) or type(number) is not int or not 1 <= number <= len(samples):
        raise ValueError(f'试验第 {event_number} 条事件没有引用的反馈样本编号')
    if batch.get('time_base') != TIME_BASE:
        raise ValueError('反馈批次缺少试验相对时间基准，无法对时')
    return batch, samples[number - 1]


def _feedback_sample(trial_id, events, reference, event_time):
    batch, raw = _feedback_record(events, reference)
    validated = Trials.feedback_batch(dict(source=batch.get('source'), samples=[raw]))
    sample = validated['samples'][0]
    delta = _check_time(Fraction(str(sample['elapsed_s'])), event_time, reference)
    return dict(sample, trial_id=trial_id, source=validated['source'],
                event_number=reference['event_number'], sample_number=reference['sample_number'], delta_s=delta)


def _trial_file(trial_path):
    if not isinstance(trial_path, str) or not trial_path:
        raise ValueError('请选择同场 trial.json')
    path = Path(trial_path)
    if path.name != 'trial.json' or not path.is_absolute():
        raise ValueError('请选择同场 trial.json')
    if path.parent.resolve() / path.name != path.resolve():
        raise ValueError('试验文件指向所选目录之外，无法确认同场关系')
    return path.resolve()


def review_grasp_evidence(doc, event_number, trial_path):
    """Resolve explicitly referenced evidence from one saved TEST_ONLY trial, without writes."""
    report = replay_grasp(doc)
    if type(event_number) is not int or not 1 <= event_number <= len(report['rows']):
        raise ValueError('请选择回放中可达的事件')
    row = report['rows'][event_number - 1]
    stamp = row['elapsed_s']
    if row['event_number'] is None or stamp is None or stamp < 0:
        raise ValueError('当前步骤缺少可用的标注事件或时间')
    event = doc['events'][event_number - 1]
    event_time = event['elapsed_s']
    refs = event.get('evidence_refs')
    if refs is None:
        return {'reason': '此事件没有原始证据引用，仍可查看阶段标注'}
    if not isinstance(refs, dict):
        raise ValueError('原始证据引用 evidence_refs 须为对象')
    trial_id = doc.get('trial_id')
    if not isinstance(trial_id, str) or not re.fullmatch(r'\d{8}_\d{6}_[0-9a-f]{8}', trial_id):
        raise ValueError('样例缺少有效的试验编号，无法确认同场关系')
    path = _trial_file(trial_path)
    trial = read_json(path)
    if not isinstance(trial, dict) or not trial.get('id'):
        raise ValueError('试验文件缺少内部编号，无法确认同场关系')
    if trial['id'] != trial_id:
        raise ValueError(f'跨试验：标注属于 {trial_id}，所选试验为 {trial["id"]}')
    if trial.get('test_only') is not True or trial.get('state') == 'running':
        raise ValueError('仅回查已保存且明确标记 TEST_ONLY 的非进行中试验')

    events = trial_events(trial)
    raw_events = trial.get('events')
    results = {}
    for role in ('palm', 'elbow', 'feedback'):
        try:
            if role == 'feedback':
                results[role] = _feedback_sample(trial_id, raw_events if isinstance(raw_events, list) else [],
                                                 refs.get(role), event_time)
            else:
                results[role] = _original_frame(path.parent, trial, events, role, refs.get(role), event_time)
        except (ValueError, OSError, RuntimeError) as exc:
            results[role] = {'reason': str(exc)}
    return dict(trial_id=trial_id, evidence=results)


def _sync_evidence(path, trial, pair, *, image=False):
    if not isinstance(pair, dict):
        raise ValueError('同步事件须包含原帧和反馈样本引用')
    ident = trial['id']
    if pair.get('trial_id') != ident:
        raise ValueError(f'跨试验：同步事件属于 {pair.get("trial_id")}，所选试验为 {ident}')
    role = pair.get('role')
    if role not in ('palm', 'elbow', 'single'):
        raise ValueError('请选择有效的录像相机角色')
    local, row, received = _camera_frame(path.parent, trial, trial_events(trial), role, pair.get('frame'))
    if row.get('source') != 'camera' or row.get('trial_id') != ident or row.get('trial_role') != role:
        raise ValueError('该原帧缺少同场本机相机收帧的记录依据')
    if 'trial_start_monotonic' in trial and received < _number(trial['trial_start_monotonic'], '试验起点'):
        raise ValueError('该原帧的收帧时间早于试验起点')
    batch, raw = _feedback_record(trial.get('events', []), pair)
    clock = batch.get('external_clock')
    if not isinstance(clock, dict) or not isinstance(clock.get('id'), str) or not clock['id'].strip():
        raise ValueError('外部时钟不明，反馈批次缺少 external_clock.id')
    unit = clock.get('unit')
    if not isinstance(unit, str) or unit not in EXTERNAL_TIME_SCALES:
        raise ValueError('外部时钟时间单位不明，反馈批次须声明 s、ms、us 或 ns')
    if not isinstance(raw, dict) or 'timestamp' not in raw:
        raise ValueError('反馈样本缺少外部原始时间 timestamp')
    validated = Trials.feedback_batch(dict(source=batch.get('source'), samples=[raw], external_clock=clock))
    sample = validated['samples'][0]
    sample['timestamp'] = str(sample['timestamp'])
    camera = dict(role=role, frame=row['frame'], received_s=received)
    if image:
        camera['image'] = _frame_image(local, role, row)
    feedback = dict(sample, source=validated['source'], clock_id=clock['id'], time_unit=unit,
                    event_number=pair['event_number'], sample_number=pair['sample_number'])
    return dict(camera=camera, feedback=feedback)


def _sync_intervals(first, second):
    a, b = first['camera'], second['camera']
    x, y = first['feedback'], second['feedback']
    if a['role'] != b['role']:
        raise ValueError('两组同步事件混用了相机角色，请选择同一路录像')
    if (x['source'], x['clock_id']) != (y['source'], y['clock_id']):
        raise ValueError('两组同步事件混用了外部时钟，请选择同一反馈来源和时钟编号')
    if a['frame'] == b['frame'] or a['received_s'] == b['received_s']:
        raise ValueError('重复同步点：两组使用同一原帧或同一收帧时刻')
    with localcontext() as context:
        context.prec = 250
        local_s = Decimal(str(b['received_s'])) - Decimal(str(a['received_s']))
        external_s = (external_timestamp(y['timestamp']) / EXTERNAL_TIME_SCALES[y['time_unit']]
                      - external_timestamp(x['timestamp']) / EXTERNAL_TIME_SCALES[x['time_unit']])
        if not external_s:
            raise ValueError('重复同步点：两组使用同一外部样本时刻')
        if local_s < 0:
            raise ValueError('第二组原帧收帧时间早于第一组')
        if external_s < 0:
            raise ValueError('第二组外部时钟时间早于第一组')
        return dict(local_s=str(local_s), external_s=str(external_s),
                    difference_ms=str((external_s - local_s) * 1000))


def sync_trial_events(args):
    """Store operator references in the finished trial so its portable ZIP retains them."""
    path = _trial_file(args.get('trial_path'))
    original = path.read_bytes()
    trial = json.loads(original.decode('utf-8-sig'))
    if not isinstance(trial, dict) or not isinstance(trial.get('id'), str) or not re.fullmatch(
            r'\d{8}_\d{6}_[0-9a-f]{8}', trial['id']):
        raise ValueError('试验文件缺少有效的内部编号')
    if trial.get('state') not in OUTCOMES:
        raise ValueError('请选择已结束且已保存结局的试验')
    pairs = trial.get('sync_event_pairs', [])
    if not isinstance(pairs, list) or len(pairs) > 2:
        raise ValueError('保存的同步事件列表无效')
    operation = args.get('operation')
    if operation == 'open':
        index = args.get('index')
        if type(index) is not int or not 0 <= index < len(pairs):
            raise ValueError('请选择已保存的同步事件')
        return _sync_evidence(path, trial, pairs[index], image=True)
    if operation == 'preview':
        return _sync_evidence(path, trial, args.get('pair'), image=True)
    if operation not in ('load', 'save'):
        raise ValueError('未知的同步事件操作')
    if operation == 'save':
        if len(pairs) == 2:
            raise ValueError('本试验已经保存两组同步事件')
        candidate = args.get('pair')
        detail = _sync_evidence(path, trial, candidate, image=True)
        pair = {key: candidate[key] for key in ('trial_id', 'role', 'frame', 'event_number', 'sample_number')}
        pairs = [*pairs, dict(pair, name=field(candidate, 'name'))]
    details = [_sync_evidence(path, trial, pair) for pair in (pairs[:-1] if operation == 'save' else pairs)]
    if operation == 'save':
        details.append(detail)
    intervals = _sync_intervals(*details) if len(details) == 2 else None
    if operation == 'save':
        if path.read_bytes() != original:
            raise ValueError('试验记录已变化，请重新打开后再保存')
        _atomic_write(path, dict(trial, sync_event_pairs=pairs))
    events = trial.get('events')
    batches = []
    for number, event in enumerate(events if isinstance(events, list) else [], 1):
        if isinstance(event, dict) and event.get('kind') == 'external_feedback':
            batch = event.get('data')
            if isinstance(batch, dict) and isinstance(batch.get('samples'), list) and batch['samples']:
                batches.append(dict(event_number=number, source=batch.get('source'), count=len(batch['samples'])))
    return dict(trial_id=trial['id'], pairs=pairs, intervals=intervals, batches=batches)


def open_offline_sample(root, practice):
    """Open the bundled reference or create a separate, initially unpaired practice trial."""
    folder = root / 'object_grasp/samples/sync_TEST_ONLY'
    files = [Path('trial.json')] + [
        Path(role) / name for role in ('palm', 'elbow')
        for name in ('frames.avi', 'frames.jsonl', 'recording.json')
    ]
    for relative in files:
        if not (folder / relative).is_file():
            raise ValueError(f'离线样例缺少 {relative.as_posix()}，请补齐项目随附的 sync_TEST_ONLY 样例目录后重试。')
    path = folder / 'trial.json'
    trial = read_json(path)
    if not isinstance(trial, dict) or trial.get('test_only') is not True:
        raise ValueError('离线样例缺少 TEST_ONLY 标记，请恢复项目随附的 trial.json。')
    report = sync_trial_events(dict(operation='load', trial_path=str(path)))
    if practice:
        output = root / 'logs/object_grasp/replay_practice_TEST_ONLY'
        output.mkdir(parents=True, exist_ok=True)
        destination = Path(mkdtemp(prefix='sync_TEST_ONLY_', dir=output))
        for relative in files[1:]:
            target = destination / relative
            target.parent.mkdir(exist_ok=True)
            copyfile(folder / relative, target)
        path = destination / 'trial.json'
        _atomic_write(path, dict(trial, sync_event_pairs=[]))
        report = sync_trial_events(dict(operation='load', trial_path=str(path)))
    return dict(report, path=str(path))
