"""PC product regressions. Fake bus, synthetic images and isolated trial directories only."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from gesture_hand.config import CHANNELS
from object_grasp.app import Workbench
from object_grasp.hand_bench import HandBench
from object_grasp.role_geometry import RoleGeometry, approve
from object_grasp.trials import Trials, export_trial_bundle, export_trial_record, material_candidate
from object_grasp.validation import fit_key


class Bus:
    def __init__(self):
        self.connected = False
        self.base = dict.fromkeys(CHANNELS, 100)
        self.startup_base = dict(self.base)
        self.base_history = {'auto': [], 'manual': []}
        self.values = dict.fromkeys(CHANNELS, 110)
        self.sent = []
        self.stops = 0
        self.core = SimpleNamespace(SERVO_LOCK=threading.RLock(), read_feedback=self.read,
                                    SETTLE_POSITION_TOLERANCE=1, RESET_TIMEOUT=2,
                                    base_positions=self.base)

    def connect(self, port):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def read(self, name):
        return self.values[name], False

    def read_offsets(self):
        return {name: self.values[name] - self.base[name] for name in CHANNELS}

    def move(self, target, speed, can_send):
        if not can_send():
            return False
        self.sent.append(dict(target))
        self.values.update({k:self.base[k]+v for k,v in target.items()})
        return True

    def move_absolute(self, target, speed, can_send=None):
        if can_send is not None and not can_send():
            return False
        self.sent.append(dict(target))
        self.values.update(target)
        self.last_feedback = self.read_offsets()
        return True

    def set_servo_base_value(self, name, value):
        previous = self.base[name]
        self.base[name] = int(value)
        return previous, int(value)

    def set_current_as_base(self):
        previous = dict(self.base)
        self.base = dict(self.values)
        return previous, dict(self.base)

    def set_current_as_servo_base(self, name):
        return self.set_servo_base_value(name, self.values[name])

    def reset_to_base(self, names, can_send=None):
        if can_send is not None and not can_send():
            return False
        self.values.update({name: self.base[name] for name in names})
        self.sent.append({name: 0 for name in names})
        return True

    def restore_startup_base(self, name):
        return self.set_servo_base_value(name, self.startup_base[name])

    def emergency_stop(self):
        self.stops += 1
        return dict.fromkeys(CHANNELS, (True, 'confirmed'))


@pytest.mark.parametrize('case', ['same_trial', 'other_trial', 'clock_missing', 'elbow_missing',
                                  'clock_outside_window', 'feedback_clock_missing', 'external_video',
                                  'legacy', 'bad_sample', 'unreachable'])
def test_grasp_flow_original_evidence(bench, tmp_path, case):
    import base64
    from object_grasp.recording import FrameRecording

    ident = '20261129_120000_abcdef01'
    root = tmp_path / 'TEST_ONLY_bundle'
    root.mkdir()
    path = root / 'trial.json'
    recording_links = {'palm': 'palm', 'elbow': 'elbow'}
    expected = {}
    for role, color in [('palm', 31), ('elbow', 70)]:
        if case == 'elbow_missing' and role == 'elbow':
            continue
        writer = FrameRecording(root / role, 'video', 20.)
        for number in range(3):
            frame = np.full((24, 32, 3), color + number, dtype=np.uint8)
            writer.write(frame, 80 + number / 2, 'TEST_ONLY', number, 1)
            if number == 2:
                expected[role] = frame
        writer.close()
    if case == 'external_video':
        recording_links['elbow'] = str(tmp_path / 'different_trial' / 'elbow')
    feedback = dict(time_base='unknown' if case == 'feedback_clock_missing' else 'seconds_since_trial_start',
                    source='TEST_ONLY sensor', samples=[
                        dict(elapsed_s=.5, channel='sensor', value=2, unit='raw'),
                        dict(elapsed_s=1, channel='sensor', value=-3, unit='raw')])
    trial = dict(id='20261129_120001_abcdef02' if case == 'other_trial' else ident,
                 state='success', test_only=True, events=[
                     dict(kind='recordings', data=recording_links),
                     dict(kind='external_feedback', data=feedback)])
    path.write_text(json.dumps(trial), encoding='utf-8')
    clock = dict(from_clock='recording_received_monotonic', to_clock='seconds_since_trial_start',
                 offset_s=-80, source='TEST_ONLY reference pulse')
    refs = {role: dict(frame=2, max_delta_s=.01, clock_relation=dict(clock)) for role in recording_links}
    refs['feedback'] = dict(event_number=2, sample_number=3 if case == 'bad_sample' else 2, max_delta_s=.01)
    if case == 'clock_missing':
        refs['palm'].pop('clock_relation')
    if case == 'clock_outside_window':
        refs['palm']['clock_relation']['offset_s'] += .5
    contact = dict(kind='grasp_stage', elapsed_s=1, data=dict(stage='grasp', evidence={'contact': 'TEST_ONLY'}))
    if case != 'legacy':
        contact['evidence_refs'] = refs
    doc = dict(test_only=True, source='TEST_ONLY', trial_id=ident, time_base='seconds_since_trial_start',
               events=[dict(kind='grasp_stage', elapsed_s=.5,
                            data=dict(stage='approach', evidence={'aligned': 'TEST_ONLY'})), contact])
    files = {file: file.read_bytes() for file in root.rglob('*') if file.is_file()}
    args = dict(document=doc, event_number=4 if case == 'unreachable' else 2, trial_path=str(path))
    if case in ('other_trial', 'unreachable'):
        with pytest.raises(ValueError, match='跨试验' if case == 'other_trial' else '可达'):
            bench.action('grasp_flow_evidence', args)
    else:
        reply = bench.action('grasp_flow_evidence', args)
        if case == 'legacy':
            assert '没有原始证据引用' in reply['reason']
        else:
            assert reply == bench.action('grasp_flow_evidence', args)
            assert reply['trial_id'] == ident
            failures = {
                'clock_missing': ('palm', '缺少对时依据'),
                'elbow_missing': ('elbow', 'elbow/frames.avi'),
                'clock_outside_window': ('palm', '超过允许'),
                'feedback_clock_missing': ('feedback', '缺少试验相对时间基准'),
                'external_video': ('elbow', '无法证明属于所选试验'),
                'bad_sample': ('feedback', '没有引用的反馈样本编号'),
            }
            for role, item in reply['evidence'].items():
                failure = failures.get(case)
                if failure and role == failure[0]:
                    assert failure[1] in item['reason']
                elif role == 'feedback':
                    assert (item['event_number'], item['sample_number'], item['elapsed_s'], item['value']) == (2, 2, 1, -3)
                else:
                    assert (item['role'], item['frame'], item['received_s'], item['elapsed_s']) == (role, 2, 81, 1)
                    png = base64.b64decode(item['image'].split(',', 1)[1])
                    actual = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
                    assert np.array_equal(actual, expected[role])
    assert files == {file: file.read_bytes() for file in root.rglob('*') if file.is_file()}
    assert bench.hand_bench.hand.sent == [] and bench.hand_bench.hand.stops == 0


@pytest.mark.parametrize('saved_start', [True, False], ids=['auto', 'manual'])
@pytest.mark.parametrize('elapsed, received, delta, available', [
    (.99, 80.99, .01, True),
    (1.01, 81.01, .01, True),
    (1.009999, 81.009999, .009999, True),
    (1.010001, 81.010001, .010001, False),
])
def test_grasp_flow_evidence_time_window(bench, tmp_path, saved_start, elapsed, received, delta, available):
    from object_grasp.recording import FrameRecording

    ident = '20261129_120000_abcdef01'
    folder = tmp_path / 'TEST_ONLY_bundle'
    path = folder / 'trial.json'
    videos = dict(palm='palm', elbow='elbow')
    trial = dict(id=ident, state='success', test_only=True, events=[
        dict(kind='recordings', data=videos),
        dict(kind='external_feedback', data=dict(time_base='seconds_since_trial_start',
             source='TEST_ONLY', samples=[dict(elapsed_s=elapsed, channel='sensor', value=3, unit='raw')]))])
    refs = dict(feedback=dict(event_number=2, sample_number=1, max_delta_s=.01))
    if saved_start:
        trial['trial_start_monotonic'] = 80
    for role in videos:
        writer = FrameRecording(folder / role, 'camera', 20, trial_identity=(ident, role))
        writer.write(np.zeros((24, 32, 3), dtype=np.uint8), received, 'TEST_ONLY', 1, 1)
        writer.close()
        refs[role] = dict(frame=0, max_delta_s=.01)
        if not saved_start:
            refs[role]['clock_relation'] = dict(from_clock='recording_received_monotonic',
                to_clock='seconds_since_trial_start', offset_s=-80, source='TEST_ONLY reference pulse')
    path.write_text(json.dumps(trial), encoding='utf-8')
    doc = dict(test_only=True, source='TEST_ONLY', trial_id=ident, time_base='seconds_since_trial_start',
               events=[dict(kind='grasp_stage', elapsed_s=.5, data=dict(stage='approach', evidence={'aligned': 'TEST_ONLY'})),
                       dict(kind='grasp_stage', elapsed_s=1, data=dict(stage='grasp', evidence={'contact': 'TEST_ONLY'}),
                            evidence_refs=refs)])

    evidence = bench.action('grasp_flow_evidence', dict(document=doc, event_number=2, trial_path=str(path)))['evidence']
    if available:
        assert {role: item.get('reason') for role, item in evidence.items()} == dict(palm=None, elbow=None, feedback=None)
        for role, item in evidence.items():
            assert (item['trial_id'], item['elapsed_s'], item['delta_s']) == (ident, elapsed, delta)
            if role == 'feedback':
                assert (item['event_number'], item['sample_number']) == (2, 1)
            else:
                assert (item['frame'], item['received_s']) == (0, received)
                assert item['image'].startswith('data:image/png;base64,')
    else:
        assert evidence == {role: {'reason': f'与标注相差 {delta} 秒，超过允许的 0.01 秒'}
                            for role in ('palm', 'elbow', 'feedback')}


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setattr('object_grasp.app.ROOT', tmp_path)
    monkeypatch.setattr('gesture_hand.robot._snapshot_file', lambda: tmp_path / 'logs' / 'base_snapshots.json')
    w = Workbench()
    bus = Bus()
    cfg = {'speed': 30, 'channels': {n:dict(enabled=n=='index', open_delta=0, closed_delta=20)
                                     for n in CHANNELS}}
    w.hand_bench = HandBench(bus, lambda: cfg)
    try:
        yield w
    finally:
        w.close()


def test_estop_reaches_bus_during_blocked_replay(bench, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    entered, release = threading.Event(), threading.Event()

    def read_evidence(*args):
        entered.set()
        assert release.wait(5)
        return {}

    monkeypatch.setattr('object_grasp.app.review_grasp_evidence', read_evidence)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replay = pool.submit(bench.action, 'grasp_flow_evidence', {})
        try:
            assert entered.wait(2)
            stop = pool.submit(bench.action, 'hand_estop', {})
            assert stop.result(timeout=1)['torque_off']
            assert bench.hand_bench.hand.stops == 1
        finally:
            release.set()
        assert replay.result() == {}


def test_estop_waits_for_active_serial_read(bench, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    entered, release = threading.Event(), threading.Event()
    bus = bench.hand_bench.hand
    def read(name):
        entered.set()
        assert release.wait(5)
        return bus.values[name], False
    bus.connected = True
    monkeypatch.setattr(bus.core, 'read_feedback', read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(bench.action, 'hand_read', {})
        try:
            assert entered.wait(2)
            stop = pool.submit(bench.action, 'hand_estop', {})
            assert bench.hand_bench.inhibit.wait(2)
            assert bus.stops == 0
        finally:
            release.set()
        assert reading.result()['feedback']
        assert stop.result()['torque_off']
        assert bus.stops == 1


def feed(w, source='camera'):
    frame = np.zeros((120,160,3), np.uint8)
    frame[20:70, 30:80, 2] = 255
    w.source, w.running = source, True
    w._ingest(frame.copy(), time.monotonic()-.55)
    w._ingest(frame.copy(), time.monotonic())
    return frame


@pytest.fixture
def workplane_rounds(bench):
    def setup(role, ident):
        folder = bench.intrinsics.root / ident
        folder.mkdir(parents=True)
        (folder / 'session.json').write_text(json.dumps(dict(
            id=ident, role=role, image_size=[640, 480], revision=1,
            result=dict(revision=1, rms_px=0.5), test_only=True)), encoding='utf-8')
        args = dict(role=role, group=ident)
        return folder, args

    def save_round(args, edge):
        run = bench.calibration_review.save('plan', dict(args, tolerance_mm=1))['active']
        for zone, value in [('center', 10), ('edge', edge)]:
            bench.calibration_review.save('check', dict(
                args, plan=run['id'], zone=zone, known_mm=10, measured_mm=value))
        return run['id']

    folder, palm = setup('palm', '20261129_120000_00000001')
    _, elbow = setup('elbow', '20261129_120000_00000002')
    older = save_round(palm, 10)
    latest = save_round(palm, 12)
    elbow_run = save_round(elbow, 10)
    return folder, palm, elbow, older, latest, elbow_run


def test_workplane_corrupt_check_keeps_current_round(bench, workplane_rounds):
    folder, palm, elbow, older, latest, _ = workplane_rounds
    service = bench.calibration_review
    initial = service.detail(**palm)
    assert (initial['active']['id'], initial['status'], initial['max_error_mm']) == (latest, '超差', 2)
    old_folder = folder / 'workplane' / older
    old_files = {p.name: p.read_bytes() for p in old_folder.iterdir()}
    edge = next(p for p in (folder / 'workplane' / latest).glob('check-*.json')
                if json.loads(p.read_bytes())['zone'] == 'edge')
    good_edge = edge.read_bytes()
    edge.write_text('{', encoding='utf-8')

    detail = service.detail(**palm)
    assert (detail['active']['id'], detail['status']) == (latest, '记录不完整')
    assert [check['zone'] for check in detail['active']['checks']] == ['center']
    assert [issue['file'] for issue in detail['active']['check_issues']] == [edge.name]
    assert [run['id'] for run in detail['history']] == [latest, older]
    assert all(check['within_tolerance'] for check in detail['history'][1]['checks'])
    assert service.detail(**elbow)['status'] == '通过'
    with pytest.raises(ValueError, match='容差计划已变化'):
        service.save('check', dict(palm, plan=older, zone='edge', known_mm=10, measured_mm=10))
    assert {p.name: p.read_bytes() for p in old_folder.iterdir()} == old_files
    saved = service.save('check', dict(palm, plan=latest, zone='center', known_mm=10, measured_mm=10))
    assert (saved['status'], len(saved['active']['checks'])) == ('记录不完整', 2)
    assert edge.read_text(encoding='utf-8') == '{'

    edge.write_bytes(good_edge)
    recovered = service.detail(**palm)
    assert (recovered['active']['id'], recovered['status'], recovered['max_error_mm']) == (latest, '超差', 2)


@pytest.mark.parametrize('operation', ['detail', 'stale_save'])
def test_workplane_corrupt_plan_cannot_reactivate_history(bench, workplane_rounds, operation):
    folder, palm, elbow, older, latest, elbow_run = workplane_rounds
    old_folder = folder / 'workplane' / older
    old_plan = old_folder / 'plan.json'
    legacy = json.loads(old_plan.read_bytes())
    legacy['created_at'] = '2026-11-01'
    old_plan.write_text(json.dumps(legacy), encoding='utf-8')
    old_files = {p.name: p.read_bytes() for p in old_folder.iterdir()}
    new_plan = folder / 'workplane' / latest / 'plan.json'
    original = new_plan.read_bytes()
    service = bench.calibration_review
    initial = service.detail(**palm)
    assert (initial['active']['id'], initial['status'], initial['max_error_mm']) == (latest, '超差', 2)
    assert [run['id'] for run in initial['history']] == [latest, older]
    new_plan.write_bytes(b'{')

    if operation == 'stale_save':
        with pytest.raises(ValueError, match=f'{latest}/plan.json'):
            bench.action('calibration_review_check',
                         dict(palm, plan=older, zone='edge', known_mm=10, measured_mm=10))
    else:
        detail = service.detail(**palm)
        assert (detail['active'], detail['status'], detail['max_error_mm']) == (None, '记录不完整', None)
        issue, = detail['plan_issues']
        assert issue['file'] == f'{latest}/plan.json' and 'JSON 无法解析' in issue['reason']
        history, = detail['history']
        assert history['id'] == older and all(c['within_tolerance'] for c in history['checks'])
        with pytest.raises(ValueError, match=f'{latest}/plan.json'):
            bench.action('calibration_review_plan', dict(palm, tolerance_mm=1))
        other = bench.action('calibration_review_check', dict(
            elbow, plan=elbow_run, zone='center', known_mm=10, measured_mm=10))['review']
        assert other['status'] == '通过' and len(other['active']['checks']) == 3

    assert new_plan.read_bytes() == b'{'
    assert {p.name: p.read_bytes() for p in old_folder.iterdir()} == old_files
    new_plan.write_bytes(original)
    reopened = type(service)(bench.intrinsics, service.preferences).detail(**palm)
    assert (reopened['active']['id'], reopened['status'], reopened['max_error_mm']) == (latest, '超差', 2)
    assert not reopened['plan_issues']


@pytest.mark.parametrize('case', ['automatic', 'old_agrees', 'old_conflicts', 'before_start',
                                  'foreign_frames', 'foreign_link', 'split_recording', 'no_camera_proof'])
def test_trial_monotonic_origin_and_portable_evidence(bench, tmp_path, monkeypatch, case):
    from zipfile import ZipFile

    bench.trials.test_only = True
    bench.dual.options = {role: dict(source='camera', camera=i)
                          for i, role in enumerate(('palm', 'elbow'))}
    for role, settings in bench.dual.options.items():
        bench.action('camera_bind', dict(role=role, binding=settings))
        stream = bench.dual.streams[role]
        stream.camera = settings['camera']
        stream.colour = 'red'
        frame = feed(stream)
    bench.action('hand_connect', {'port': 'TEST_ONLY'})
    bench.action('hand_capture', {'name': 'pose'})
    origin = time.monotonic()
    clocks = iter(origin + delta for delta in (0, .125, .25, .5, .6, .7, .75))
    monkeypatch.setattr('object_grasp.trials.time', SimpleNamespace(monotonic=lambda: next(clocks)))
    palm = bench.dual.streams['palm']
    foreign_id = '20261128_120000_000000ff'
    if case in ('foreign_link', 'split_recording'):
        palm.start_recording(tmp_path / 'external_recording_TEST_ONLY' / 'palm')
        pre = palm.recorder
        palm._ingest(frame.copy(), origin)
    trial = bench.action('trial_start', dict(object_id='TEST_ONLY cup', condition='desk',
                         criterion='held', template='pose', policy='fixed',
                         recording_mode='dedicated' if case == 'split_recording' else 'reuse'))['trial']
    ident = trial['id']
    path = bench.trials.root / ident / 'trial.json'
    assert trial['trial_start_monotonic'] == bench.trials.started == origin
    if case == 'split_recording':
        bench.action('dual_record_stop', {})
        assert all(s.recorder.active for s in bench.dual.streams.values())
    assert json.loads(path.read_bytes())['trial_start_monotonic'] == origin
    assert [e['elapsed_s'] for e in trial['events']] == [.125, .25]
    if case in ('foreign_frames', 'no_camera_proof'):
        palm.recorder.trial_identity = (foreign_id, 'palm') if case == 'foreign_frames' else None
    for role, stream in bench.dual.streams.items():
        before_start = role == 'palm' and case == 'before_start'
        stream._ingest(frame, origin + (-.25 if before_start else .25))
    feedback = dict(source='TEST_ONLY sensor',
                    samples=[dict(elapsed_s=.25, channel='contact', value=4, unit='raw')])
    bench.action('trial_attach_feedback', dict(feedback, id=ident))
    saved = bench.action('trial_finish', {'id': ident, 'outcome': 'unknown'})['trial']
    if case == 'foreign_link':
        palm.stop_recording()
    if case == 'split_recording':
        assert not pre.active and pre.count == 1 and (pre.folder / 'frames.avi').is_file()
        assert palm.recorder.trial_identity == (ident, 'palm')
    assert saved['trial_start_monotonic'] == origin and saved['duration_s'] == .75
    assert json.loads(path.read_bytes()) == json.loads(json.dumps(saved))
    assert next(clocks, None) is None
    refs = dict(palm=dict(frame=0, max_delta_s=.001), elbow=dict(frame=0, max_delta_s=.001),
                feedback=dict(event_number=3, sample_number=1, max_delta_s=.001))
    if case in ('old_agrees', 'old_conflicts'):
        refs['palm']['clock_relation'] = dict(from_clock='recording_received_monotonic',
                                            to_clock='seconds_since_trial_start',
                                            offset_s=-origin + (.125 if case == 'old_conflicts' else 0),
                                            source='TEST_ONLY manual')
    doc = dict(test_only=True, source='TEST_ONLY', trial_id=ident, time_base='seconds_since_trial_start',
               events=[dict(kind='grasp_stage', elapsed_s=.125,
                            data=dict(stage='approach', evidence={'aligned': 'TEST_ONLY'})),
                       dict(kind='grasp_stage', elapsed_s=.25, evidence_refs=refs,
                            data=dict(stage='grasp', evidence={'contact': 'TEST_ONLY'}))])

    def evidence(location):
        return bench.action('grasp_flow_evidence', dict(document=doc, event_number=2,
                            trial_path=str(location)))['evidence']

    original = evidence(path)
    assert (original['elbow']['frame'], original['elbow']['elapsed_s']) == (0, .25)
    assert '本机 monotonic' in original['elbow']['clock_source']
    assert (original['feedback']['elapsed_s'], original['feedback']['value']) == (.25, 4)
    reasons = dict(old_conflicts='与保存的试验起点冲突', before_start='收帧时间早于试验起点',
                   foreign_frames=foreign_id, foreign_link='录像来自外部会话', no_camera_proof='缺少同场本机')
    if case in reasons:
        assert reasons[case] in original['palm']['reason']
    else:
        assert (original['palm']['frame'], original['palm']['elapsed_s']) == (0, .25)
        assert original['palm']['clock_source'] == original['elbow']['clock_source']
    output = tmp_path / 'TEST_ONLY.zip'
    export_trial_bundle(bench.trials.review(ident), output, bench.trials.root)
    moved = tmp_path / 'moved_TEST_ONLY'
    with ZipFile(output) as archive:
        archive.extractall(moved)
    assert evidence(moved / 'trial.json') == original
    assert not bench.hand_bench.hand.sent


@pytest.mark.parametrize(('case', 'expected'), [
    ('positive', '20'), ('negative', '-20'),
    ('cross', '跨试验'), ('role', '混用了相机角色'), ('clock', '混用了外部时钟'),
    ('unit', '时间单位不明'), ('legacy', '外部时钟不明'),
    ('missing_timestamp', '缺少外部原始时间'),
    ('frame_duplicate', '同一原帧'), ('sample_duplicate', '同一外部样本时刻'),
    ('frame_reverse', '原帧收帧时间早于'), ('sample_reverse', '外部时钟时间早于'),
])
def test_trial_sync_event_pairs(bench, tmp_path, monkeypatch, case, expected):
    from decimal import Decimal
    from zipfile import ZipFile

    bench.trials.test_only = True
    bench.dual.options = {role: dict(source='camera', camera=i)
                          for i, role in enumerate(('palm', 'elbow'))}
    for role, settings in bench.dual.options.items():
        bench.action('camera_bind', dict(role=role, binding=settings))
        stream = bench.dual.streams[role]
        stream.camera = settings['camera']
        stream.colour = 'red'
        frame = feed(stream)
    bench.action('hand_connect', {'port': 'TEST_ONLY'})
    bench.action('hand_capture', {'name': 'pose'})
    clock = SimpleNamespace(now=1000.)
    monkeypatch.setattr('object_grasp.trials.time', SimpleNamespace(monotonic=lambda: clock.now))
    trial = bench.action('trial_start', dict(object_id='TEST_ONLY sync', condition='desk',
                         criterion='held', template='pose', policy='fixed'))['trial']
    ident = trial['id']
    path = bench.trials.root / ident / 'trial.json'
    for stream in bench.dual.streams.values():
        for number, offset in enumerate((1., 11.02 if case == 'negative' else 11.)):
            sample_frame = frame.copy()
            sample_frame[:12, :12] = (20 + number * 100, 0, 0)
            stream._ingest(sample_frame, 1000 + offset)
    clock.now = 1020.
    raw_times = ['1800000000000000001', '1800000010000000001' if case == 'negative' else '1800000010020000001']
    metadata = dict(id='TEST_ONLY oscillator', unit='ns')
    for index, raw in enumerate(raw_times):
        sample = dict(elapsed_s=1 + index * 10, channel='contact', value=index, unit='raw', timestamp=raw)
        batch = dict(source='TEST_ONLY sensor', samples=[sample], external_clock=dict(metadata))
        if index == 1 and case == 'clock':
            batch['external_clock']['id'] = 'other TEST_ONLY oscillator'
        if index == 1 and case == 'legacy':
            batch.pop('external_clock')
        if index == 1 and case == 'missing_timestamp':
            sample.pop('timestamp')
        if index == 1 and case == 'unit':
            with pytest.raises(ValueError, match=expected):
                bench.action('trial_preview_feedback', dict(batch, external_clock=dict(metadata, unit='unknown')))
        bench.action('trial_attach_feedback', dict(batch, id=ident))
    saved = bench.action('trial_finish', {'id': ident, 'outcome': 'unknown'})['trial']
    batches = [i for i, event in enumerate(saved['events'], 1) if event['kind'] == 'external_feedback']
    if case == 'unit':  # An older or independently edited file with unrecognised timing metadata.
        saved['events'][batches[-1] - 1]['data']['external_clock']['unit'] = 'unknown'
        path.write_text(json.dumps(saved), encoding='utf-8')
    first, second = [dict(trial_id=ident, name=name, role='palm', frame=i, event_number=batches[i], sample_number=1)
                     for i, name in enumerate(('首次接触', '释放'))]
    if case == 'cross':
        second['trial_id'] = '20261129_000000_00000000'
    if case == 'role':
        second['role'] = 'elbow'
    if case == 'frame_duplicate':
        second['frame'] = first['frame']
    if case == 'sample_duplicate':
        second['event_number'] = first['event_number']
    if case == 'frame_reverse':
        first['frame'], second['frame'] = second['frame'], first['frame']
    if case == 'sample_reverse':
        first['event_number'], second['event_number'] = second['event_number'], first['event_number']

    def sync(operation, location=path, **args):
        return bench.action('trial_sync_events', dict(operation=operation, trial_path=str(location), **args))

    baseline = json.loads(path.read_bytes())
    assert not sync('load')['pairs']
    before_preview = path.read_bytes()
    preview = sync('preview', pair=first)
    assert path.read_bytes() == before_preview and preview['camera']['image'].startswith('data:image/png;base64,')
    assert sync('save', pair=first)['intervals'] is None
    assert sync('load')['pairs'] == [first]
    assert sync('open', index=0) == preview
    if case not in ('positive', 'negative'):
        one_pair = path.read_bytes()
        with pytest.raises(ValueError, match=expected):
            sync('save', pair=second)
        assert path.read_bytes() == one_pair
        return
    report = sync('save', pair=second)
    assert Decimal(report['intervals']['difference_ms']) == Decimal(expected)
    assert [Decimal(report['intervals'][key]) for key in ('local_s', 'external_s')] == (
        [Decimal('10.020'), Decimal('10.000')] if case == 'negative'
        else [Decimal('10.000'), Decimal('10.020')])
    saved_with_pairs = json.loads(path.read_bytes())
    assert saved_with_pairs.pop('sync_event_pairs') == [first, second]
    assert saved_with_pairs == baseline
    output = tmp_path / 'sync_TEST_ONLY.zip'
    export_trial_bundle(bench.trials.review(ident), output, bench.trials.root)
    moved = tmp_path / 'moved_TEST_ONLY'
    with ZipFile(output) as archive:
        archive.extractall(moved)
    assert sync('load', moved / 'trial.json') == report
    assert sync('open', moved / 'trial.json', index=1) == sync('open', index=1)
    assert not bench.hand_bench.hand.sent


def test_bundled_sync_sample_and_isolated_practice(bench, tmp_path):
    from decimal import Decimal

    relative = Path('object_grasp/samples/sync_TEST_ONLY')
    folder = tmp_path / relative
    shutil.copytree(Path(__file__).resolve().parents[1] / relative, folder)
    before = {file: file.read_bytes() for file in folder.rglob('*') if file.is_file()}
    statistics = [bench.action('trial_policy_comparison', {'scope': scope})
                  for scope in ('official', 'test_only')]

    sample = bench.action('grasp_offline_sample', {})
    assert Path(sample['path']) == folder / 'trial.json'
    assert [Decimal(sample['intervals'][key]) for key in ('local_s', 'external_s', 'difference_ms')] == [
        Decimal('10.000'), Decimal('10.020'), Decimal('20')]
    practice = bench.action('grasp_offline_sample', {'practice': True})
    path = Path(practice['path'])
    assert path.is_relative_to(tmp_path / 'logs/object_grasp/replay_practice_TEST_ONLY')
    assert practice['pairs'] == []
    assert json.loads(path.read_bytes())['test_only'] is True
    for index, pair in enumerate(sample['pairs']):
        evidence = bench.action('trial_sync_events', dict(operation='open', trial_path=sample['path'], index=index))
        assert evidence['camera']['role'] == 'palm' and evidence['camera']['frame'] == index
        assert evidence['camera']['image'].startswith('data:image/png;base64,')
        assert (evidence['feedback']['event_number'], evidence['feedback']['sample_number']) == (index + 3, 1)
        saved = bench.action('trial_sync_events', dict(operation='save', trial_path=str(path), pair=pair))
    assert saved['intervals'] == sample['intervals']
    assert json.loads(path.read_bytes())['sync_event_pairs'] == sample['pairs']
    assert bench.action('grasp_offline_sample', {}) == sample
    assert all(file.read_bytes() == contents for file, contents in before.items())
    assert bench.action('grasp_offline_sample', {'practice': True})['path'] != str(path)
    assert list(bench.trials.records(for_review=True)) == []
    assert [bench.action('trial_policy_comparison', {'scope': scope})
            for scope in ('official', 'test_only')] == statistics
    assert not bench.hand_bench.hand.sent


def test_bundled_sync_sample_reports_missing_asset(bench, tmp_path):
    relative = Path('object_grasp/samples/sync_TEST_ONLY')
    shutil.copytree(Path(__file__).resolve().parents[1] / relative, tmp_path / relative,
                    ignore=lambda folder, names: {'frames.avi'} if Path(folder).name == 'elbow' else set())
    with pytest.raises(ValueError, match=r'离线样例缺少 elbow/frames\.avi.*补齐'):
        bench.action('grasp_offline_sample', {})
    with pytest.raises(ValueError, match=r'离线样例缺少 elbow/frames\.avi.*补齐'):
        bench.action('grasp_offline_sample', {'practice': True})
    assert not (tmp_path / 'logs/object_grasp/replay_practice_TEST_ONLY').exists()


def test_hand_bench_capture_play_fault_and_reconnect(bench):
    b = bench.hand_bench
    bench.action('hand_connect',{'port':'FAKE'})
    bench.action('hand_capture',{'name':'demo'})
    assert not b.hand.sent
    with pytest.raises(ValueError):
        bench.action('hand_play', {'name':'demo','confirmed':False})
    b.hand.values['index'] = 100
    bench.action('hand_play', {'name':'demo','confirmed':True})
    assert b.hand.sent == [{'index':10}]
    b.check_motion()
    assert b.pending is None
    b.hand.values['index'] = 500
    with pytest.raises(ValueError):
        bench.action('hand_play', {'name':'demo','confirmed':True})
    bench.action('hand_estop',{})
    assert b.latched
    bench.action('hand_disconnect',{})
    bench.action('hand_connect',{'port':'FAKE'})
    assert not b.poses and not b.latched


def test_register_verified_endpoint_without_moving_and_recheck_limits(bench):
    bench.action('hand_connect', {'port':'FAKE'})
    args = dict(fingers=['index'], endpoint='closed', name='pinch')
    with pytest.raises(ValueError, match='确认'):
        bench.action('hand_register_endpoint', args)
    bench.action('hand_register_endpoint', dict(args, confirmed=True))
    hand = bench.hand_bench
    assert hand.poses['pinch'] == {'index':20} and not hand.hand.sent
    assert hand.pose_sources['pinch'] == 'closed_endpoint'
    preview = bench.action('hand_preview', {'name':'pinch'})['plan']
    assert preview['channels']['index'] == dict(baseline=100, delta=20, absolute=120)
    with pytest.raises(ValueError, match='重新预览'):
        bench.action('hand_play', {'name':'pinch', 'confirmed':True, 'reviewed':dict(preview, speed=0)})
    cfg = hand.config_loader()
    cfg['channels']['index']['closed_delta'] = 19
    with pytest.raises(ValueError, match='端点'):
        bench.action('hand_play', {'name':'pinch', 'confirmed':True})
    assert not hand.hand.sent


def test_physical_trial_replay_feedback_and_report(bench):
    frame = feed(bench)
    bench.action('hand_connect',{'port':'FAKE'})
    bench.action('hand_capture',{'name':'measured'})
    args = dict(object_id='cup1',condition='desk',criterion='held',template='measured',policy='fixed',material='paper')
    plan = bench.action('physical_preview', {'name':'measured'})['plan']
    ident = bench.action('physical_start', dict(args, confirmed=True, reviewed=plan))['trial']['id']
    bench._ingest(frame.copy(), time.monotonic())
    assert len(bench.hand_bench.hand.sent) == 1
    deadline=time.monotonic()+1
    while bench.hand_bench.pending and time.monotonic()<deadline:
        time.sleep(.02)
    bench.action('trial_attach_feedback', {'id':ident,'source':'test fixture',
                 'samples':[dict(elapsed_s=0.,channel='tip',unit='raw',value=12)]})
    with pytest.raises(ValueError):
        bench.action('trial_attach_feedback',{'id':ident,'source':'test','samples':[{'elapsed_s':-1}]})
    with pytest.raises(ValueError, match='人工介入'):
        bench.action('trial_finish', {'id':ident, 'outcome':'success', 'operator_interventions':-1})
    for stale in ('previous_trial', None):
        with pytest.raises(ValueError, match='编号'):
            bench.action('trial_finish', {'id':stale, 'outcome':'success'})
        assert bench.trials.current['id'] == ident and bench.recorder.active
    doc = bench.action('trial_finish',{'id':ident,'outcome':'success','retries':0,'operator_interventions':2})['trial']
    assert doc['operator_interventions'] == 2
    assert doc['execution']=='operator_assisted' and not doc['tactile_available']
    assert {'recordings','position_confirmed','external_feedback'} <= {r['kind'] for r in doc['events']}
    assert (bench.trials.root/ident/'single'/'frames.avi').is_file()
    assert bench.action('trial_report',{})['groups'][0]['success']==1
    assert Trials(bench.trials.root).read(ident)['state']=='success'
    opt=bench.action('trial_recommend', args)
    assert opt['template']=='measured' and opt['channels']==['index']
    assert opt['visual_material_candidate']=='未知'


def test_trial_aborted_before_dispatch_retains_unknown_and_stays_out_of_comparison(bench, monkeypatch):
    feed(bench)
    bench.action('hand_connect', {'port': 'FAKE'})
    bench.action('hand_capture', {'name': 'measured'})
    args = dict(object_id='cup1', condition='desk', criterion='held', template='measured', policy='fixed')
    plan = bench.action('physical_preview', {'name': 'measured'})['plan']
    monkeypatch.setattr(bench, '_trial_target_current', lambda: False)
    with pytest.raises(ValueError, match='目标已变化'):
        bench.action('physical_start', dict(args, confirmed=True, reviewed=plan))
    assert not bench.hand_bench.hand.sent
    ident = bench.trials.report()['recent'][0]['id']
    doc = bench.action('trial_record', {'id': ident})['trial']
    assert doc['state'] == 'unknown' and doc['confirmed_command_count'] == 0
    assert doc['dropped'] is None
    assert not bench.action('trial_policy_comparison', {})['groups']


def test_physical_start_stops_hand_if_sent_pose_cannot_be_recorded(bench, monkeypatch):
    feed(bench)
    bench.action('hand_connect', {'port': 'FAKE'})
    bench.action('hand_capture', {'name': 'measured'})
    plan = bench.action('physical_preview', {'name': 'measured'})['plan']
    bus = bench.hand_bench.hand
    assert not bus.sent
    record_event = bench.trials.event

    def fail_to_record_pose(kind, data):
        if kind == 'hand_play':
            assert len(bus.sent) == 1
            raise OSError('pose event write failed')
        return record_event(kind, data)

    monkeypatch.setattr(bench.trials, 'event', fail_to_record_pose)
    args = dict(object_id='cup1', condition='desk', criterion='held', template='measured',
                policy='fixed', confirmed=True, reviewed=plan)
    with pytest.raises(OSError, match='pose event write failed'):
        bench.action('physical_start', args)

    assert bench.hand_bench.latched and bus.stops == 1
    assert bench.trials.current is None
    ident = bench.trials.report()['recent'][0]['id']
    assert bench.trials.read(ident)['state'] == 'unknown'


def test_trial_decision_review_exact_number_and_trial_link(bench):
    decision_id = 'a' * 32
    decision_path = bench.trials.root / 'rule_decisions' / (decision_id + '.json')
    decision_path.parent.mkdir(parents=True)
    proposal = {'template': 'pinch', 'template_reference_ids': ['20261128_184144_00000009']}
    data = dict(id=decision_id, status='recommended', test_only=True, object_id='A',
                condition='desk', criterion='hold', proposal=proposal, created='2026-11-29T10:00:00+08:00')
    decision_path.write_text(json.dumps(data), encoding='utf-8')
    read = lambda: bench.action('trial_review_rule_decision', {'id': decision_id})
    assert read() == {'decision': data, 'trial': None}

    trial_id = '20261128_184144_00000001'
    trial_path = bench.trials.root / trial_id / 'trial.json'
    trial_path.parent.mkdir()
    trial = dict(data, id=trial_id, rule_decision_id=decision_id, template='pinch', policy='rule',
                 trial_mode='holdout', state='unknown', events=[])
    for changes in ({'test_only': False}, {'condition': 'other'}, {'template': 'other'}):
        trial_path.write_text(json.dumps(dict(trial, **changes)), encoding='utf-8')
        assert read()['trial'] is None
    trial_path.write_text(json.dumps(trial), encoding='utf-8')
    assert read()['trial'] == {'id': trial_id, 'state': 'unknown', 'has_execution': False}
    trial['events'] = [{'kind': 'hand_play', 'data': {'name': 'pinch'}}]
    trial_path.write_text(json.dumps(trial), encoding='utf-8')
    original = trial_path.read_bytes(), decision_path.read_bytes()
    assert read()['trial'] == {'id': trial_id, 'state': 'unknown', 'has_execution': True}
    assert original == (trial_path.read_bytes(), decision_path.read_bytes())
    with pytest.raises(ValueError, match='找不到'):
        bench.action('trial_review_rule_decision', {'id': 'b' * 32})
    duplicate_id = '20261128_184144_00000002'
    duplicate = bench.trials.root / duplicate_id / 'trial.json'
    duplicate.parent.mkdir()
    duplicate.write_text(json.dumps(dict(trial, id=duplicate_id)), encoding='utf-8')
    with pytest.raises(ValueError, match='对应多个试验'):
        read()


def test_relocated_trial_uses_camera_files_from_selected_copy(bench, tmp_path):
    ident = '20261128_184144_00000008'
    selected = bench.trials.root / ident
    previous = tmp_path / 'previous' / ident
    for folder in (selected, previous):
        (folder / 'palm').mkdir(parents=True)
        (folder / 'palm/frames.avi').write_bytes(b'TEST_ONLY ' + folder.parent.name.encode())
        (folder / 'elbow').mkdir()
        (folder / 'elbow/frames.avi').write_bytes(b'TEST_ONLY elbow')
    # A copied trial keeps absolute metadata from the original, which still exists.
    (previous / 'palm/frames.jsonl').touch()
    (previous / 'single').mkdir()
    (previous / 'single/frames.avi').touch()
    (selected / 'trial.json').write_text(json.dumps({'id': ident, 'test_only': True, 'events': [
        {'kind': 'recordings', 'data': {role: str(previous / role) for role in ('palm', 'elbow', 'single')}}
    ]}), encoding='utf-8')
    result = bench.action('trial_record', {'id': ident})
    for role in ('palm', 'elbow'):
        assert Path(result['review']['recordings'][role]['path']) == selected / role
    assert result['review']['recordings']['palm']['frames.jsonl'] is False
    assert result['review']['recordings']['single']['frames.avi'] is False


def test_offline_feedback_preview_uses_relative_samples_without_creating_trial(bench):
    rows = [dict(elapsed_s=0., channel='A', unit='raw', value=0),
            dict(elapsed_s=1.5, channel='B', unit='mm', value=-3)]
    request = dict(source='TEST_ONLY fixture', samples=rows)
    assert bench.action('trial_preview_feedback', request)['batch'] == dict(request, time_base='seconds_since_trial_start')
    for changes in [dict(elapsed_s=-1), dict(value=float('inf')), dict(unit=''), dict(elapsed_s=True)]:
        with pytest.raises(ValueError):
            bench.action('trial_preview_feedback', dict(request, samples=[dict(rows[0], **changes)]))
    with pytest.raises(ValueError):
        bench.action('trial_preview_feedback', dict(request, samples=rows[::-1]))
    assert not bench.trials.root.exists() and not bench.hand_bench.hand.sent


def test_feedback_import_locates_first_error_and_keeps_batches_atomic(bench):
    feed(bench)
    bench.action('hand_connect', {'port': 'FAKE'})
    bench.action('hand_capture', {'name': 'measured'})
    bench.trials.test_only = True
    trial = bench.action('trial_start', dict(object_id='TEST_ONLY cup', condition='desk',
                                            criterion='held', template='measured', policy='fixed'))['trial']
    ident = trial['id']
    path = bench.trials.root / ident / 'trial.json'
    bench.trials.started -= 10

    def sample(stamp, **changes):
        return dict({'elapsed_s': stamp, 'channel': 'A', 'unit': 'raw', 'value': 1}, **changes)

    def send(action, rows):
        return bench.action(f'trial_{action}_feedback', dict(id=ident, source='TEST_ONLY', samples=rows))

    def reject(rows, reason, *actions):
        original = path.read_bytes()
        current = bench.trials.current
        for action in actions:
            with pytest.raises(ValueError, match=reason):
                send(action, rows)
            assert path.read_bytes() == original and bench.trials.current is current

    reject([sample(-1)], '第 1 条样本的 elapsed_s 须为非负数', 'preview', 'attach')
    send('attach', [sample(1)])
    for row, field in ((sample(2, value='bad'), 'value'), (sample(True), 'elapsed_s'),
                       (sample(2, channel=''), 'channel'), (sample(2, unit='x' * 241), 'unit'),
                       (None, '须为对象')):
        reject([sample(2), row, sample(-1)], f'第 2 条样本.*{field}', 'preview', 'attach')
    reject([sample(2), sample(3), sample(3), sample(2)],
           '第 4 条样本的 elapsed_s 小于上一条样本的时间', 'preview', 'attach')
    reject([sample(.9), sample(2)], '第 1 条样本的 elapsed_s 早于上批末条样本的时间', 'attach')
    reject([sample(2), sample(3600)], '第 2 条样本的 elapsed_s 超出当前试验时长', 'attach')
    corrected = [sample(1), sample(1, channel='B'), sample(2)]
    assert send('preview', corrected)['batch']['samples'] == corrected
    assert send('attach', corrected) == {'id': ident, 'samples_recorded': 3}
    feedback = [e['data']['samples'] for e in json.loads(path.read_bytes())['events']
                if e['kind'] == 'external_feedback']
    assert feedback == [[sample(1)], corrected]


@pytest.mark.parametrize('scenario, final_stage, event_number, reason', [
    ('complete', '放置', 5, '五步回放完成'),
    ('missing_evidence', '放置', 5, '释放（release）'),
    ('wrong_order', '抓持', 2, '应为「抓持」，实际为「复查」'),
    ('explicit_stop', '提起', 4, '记录停止：标注物体滑动'),
    ('time_reversal', '复查', 3, '时间早于上一条事件'),
    ('truncated', '提起', None, '文件已结束，缺少「提起」事件'),
    ('trailing_duplicate', '流程结束后', 6, '放置后又记录「放置」'),
])
def test_grasp_flow_replay_is_deterministic_and_never_sends(
        bench, scenario, final_stage, event_number, reason):
    events = [dict(kind='grasp_stage', elapsed_s=index, data=dict(stage=stage, evidence=evidence))
              for index, (stage, evidence) in enumerate([
                  ('approach', {'aligned': '对齐标注'}),
                  ('grasp', {'contact': '接触标注'}),
                  ('recheck', {'hold_confirmed': '稳定标注'}),
                  ('lift', {'lift_off': '离台标注'}),
                  ('place', {'supported': '支撑标注', 'release': '释放标注'}),
              ])]
    if scenario == 'missing_evidence':
        del events[4]['data']['evidence']['release']
    elif scenario == 'wrong_order':
        events[1], events[2] = events[2], events[1]
    elif scenario == 'explicit_stop':
        events.insert(3, dict(kind='grasp_stop', elapsed_s=2, data={'reason': '标注物体滑动'}))
        events[-1] = None  # Even malformed events after the stop must not be processed.
    elif scenario == 'time_reversal':
        events[2]['elapsed_s'] = .5
    elif scenario == 'truncated':
        del events[3:]
    elif scenario == 'trailing_duplicate':
        events.append(events[-1])

    args = dict(document=dict(test_only=True, source='TEST_ONLY annotations',
                              time_base='seconds_since_trial_start', events=events))
    original = json.dumps(args)
    bench.action('hand_connect', {'port': 'FAKE'})
    bus = bench.hand_bench.hand
    report = bench.action('grasp_flow_replay', args)
    assert bench.action('grasp_flow_replay', args) == report
    assert json.dumps(args) == original
    assert report['complete'] is (scenario == 'complete')
    final = report['rows'][-1]
    assert final['decision'] == ('完成' if scenario == 'complete' else '停止')
    assert final['event_number'] == event_number and final['stage'] == final_stage
    assert reason in final['reason']
    if scenario == 'complete':
        assert [row['elapsed_s'] for row in report['rows']] == list(range(5))
        assert [item['text'] for item in final['evidence']] == ['支撑标注', '释放标注']
    if scenario == 'explicit_stop':
        assert final['evidence'] == [{'label': '停止标注', 'text': '标注物体滑动'}]
    assert bench.trials.current is None and not list(bench.trials.root.glob('*/trial.json'))
    assert bus.sent == [] and bus.stops == 0


@pytest.mark.parametrize('field, value, reason', [
    ('test_only', 1, 'test_only 为 true'),
    ('time_base', 'unknown', '时间基准 time_base'),
])
def test_grasp_flow_replay_rejects_unknown_scope_or_clock(bench, field, value, reason):
    doc = dict(test_only=True, source='TEST_ONLY annotations',
               time_base='seconds_since_trial_start', events=[])
    doc[field] = value
    with pytest.raises(ValueError, match=reason):
        bench.action('grasp_flow_replay', {'document': doc})


def test_physical_trial_rejects_lost_target_before_write(bench):
    feed(bench)
    bench.action('hand_connect',{'port':'FAKE'})
    bench.action('hand_capture',{'name':'measured'})
    bench.action('trial_start',dict(object_id='cup1',condition='desk',criterion='held',template='measured',policy='fixed'))
    bench.observation = None
    with pytest.raises(ValueError,match='目标已变化'):
        bench.action('hand_play',{'name':'measured','confirmed':True})
    assert not bench.hand_bench.hand.sent


@pytest.mark.parametrize('action', ['trial_save_rule_non_execution', 'trial_start'])
def test_rule_decision_write_rechecks_missing_registration_time(bench, monkeypatch, action):
    feed(bench)
    obs = dict(bench._agent_observation(), appearance=[.15] * 6, bbox=[10, 10, 20, 10])
    monkeypatch.setattr(bench, '_agent_observation', lambda: dict(obs))
    bench.action('hand_connect', {'port': 'FAKE'})
    bench.action('hand_capture', {'name': 'pinch'})
    args = dict(object_id='TEST_ONLY target', condition='desk', criterion='held',
                template='pinch', policy='rule', trial_mode='holdout')
    bench.trials.test_only = True
    records = bench.trials.records

    def test_records(*, for_review=False):
        return (doc for doc in records(for_review=True) if doc.get('test_only') is True)

    monkeypatch.setattr(bench.trials, 'records', test_records)
    for number, width, feature, material, state in ((1, 18, .10, '纸', 'success'),
                                                    (2, 22, .20, '纸', 'success'),
                                                    (3, 25, .85, '金属', 'failure')):
        ident = f'20261128_120000_{number:08x}'
        path = bench.trials.root / ident / 'trial.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(args, id=ident, object_id=f'TEST_ONLY reference {number}',
                                        policy='fixed', test_only=True, material=material,
                                        observation=dict(obs, appearance=[feature] * 6, bbox=[10, 10, width, 10]),
                                        servo_baseline={'index': 100}, target_offsets={'index': 10},
                                        events=[dict(kind='position_confirmed', data={'template': 'pinch'})],
                                        state=state, duration_s=1)), encoding='utf-8')

    ident = 'a' * 32
    decision = bench.action('trial_register_rule_decision', dict(args, request_id=ident))['decision']
    assert decision['status'] == 'recommended' and decision['proposal']['template'] == 'pinch'
    assert bench.action('trial_review_rule_decision', {'id': ident})['decision'] == decision
    path = bench.trials.root / 'rule_decisions' / f'{ident}.json'
    damaged = dict(decision)
    del damaged['created']
    path.write_text(json.dumps(damaged), encoding='utf-8')
    original = path.read_bytes()
    trial_paths = {p: p.read_bytes() for p in bench.trials.root.glob('*/trial.json')}
    with pytest.raises(ValueError, match='登记时间（created）') as read_error:
        bench.action('trial_review_rule_decision', {'id': ident})
    with pytest.raises(ValueError) as write_error:
        bench.action(action, dict(args, rule_decision_id=ident, non_execution_reason='TEST_ONLY 取消'))
    assert str(write_error.value) == str(read_error.value)
    assert path.read_bytes() == original
    assert {p: p.read_bytes() for p in bench.trials.root.glob('*/trial.json')} == trial_paths
    assert bench.trials.current is None and not bench.hand_bench.hand.sent


def test_field_holdout_rechecks_both_entry_points_and_keeps_modes_separate(bench, monkeypatch):
    feed(bench)
    obs = dict(bench._agent_observation(), appearance=[.15] * 6, bbox=[10, 10, 20, 10])
    monkeypatch.setattr(bench, '_agent_observation', lambda: dict(obs))
    bench.action('hand_connect', {'port': 'FAKE'})
    bench.action('hand_capture', {'name': 'pinch'})
    args = dict(object_id='A', condition='desk', criterion='held', template='pinch', policy='rule', material='金属')
    holdout = dict(args, trial_mode='holdout')

    def register(number, **changes):
        request = dict(holdout, request_id=f'{number:032x}')
        return bench.action('trial_register_rule_decision', {**request, **changes})['decision']

    def save(number, object_id, *, width=20, feature=.15, **changes):
        ident = f'20261128_120000_{number:08x}'
        doc = dict(args, id=ident, object_id=object_id, material='纸', policy='fixed',
                   observation=dict(obs, bbox=[10, 10, width, 10], appearance=[feature] * 6),
                   servo_baseline={'index': 100}, target_offsets={'index': 10},
                   events=[dict(kind='position_confirmed', data={'template': 'pinch'})],
                   state='success', dropped=False, retries=0, duration_s=1)
        doc.update(changes)
        path = bench.trials.root / ident / 'trial.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(doc), encoding='utf-8')
        return ident

    legacy = save(1, 'A')
    ordinary = save(2, 'A', trial_mode='ordinary')
    other_placement = save(3, ' A ', condition='side', trial_mode='holdout')
    save(4, 'TEST_ONLY other', test_only=True)
    assert bench.action('trial_recommend', args)['template'] == 'pinch'
    refused = bench.action('trial_recommend', holdout)
    assert refused['template'] is None and '排除该物体全部历史' in refused['reason']
    assert not refused['material_reference_ids'] and not refused['template_reference_ids']
    with pytest.raises(ValueError, match='排除该物体全部历史'):
        bench.action('physical_preview', dict(holdout, name='pinch'))
    with pytest.raises(ValueError, match='排除该物体全部历史'):
        bench.action('trial_start', dict(holdout, rule_recommendation={'template': 'pinch'}))
    assert not bench.trials.current and not bench.hand_bench.hand.sent
    assert len(list(bench.trials.root.glob('*/trial.json'))) == 4
    assert not list(bench.trials.rule_decisions())
    first = register(1)
    assert first['status'] == 'refused' and first['reason'] == refused['reason']

    ref1 = save(5, 'B', width=18, feature=.10)
    ref2 = save(6, 'C', width=22, feature=.20)
    ref3 = save(7, 'D', width=25, feature=.85, material='金属', state='failure')
    proposal = bench.action('trial_recommend', holdout)
    assert proposal['template'] == 'pinch' and proposal['fingers'] == ['食指']
    assert proposal['visual_material_candidate'] == '纸' and proposal['evidence'] == {'pinch': [2, 2]}
    assert set(proposal['material_reference_ids']) == {ref1, ref2, ref3}
    assert set(proposal['template_reference_ids']) == {ref1, ref2}
    assert bench.action('trial_recommend', dict(holdout, material='任意', state='failure')) == proposal
    assert register(1) == first
    with pytest.raises(ValueError, match='其他条件'):
        register(1, condition='changed')
    unexecuted = register(2)
    second = register(3, test_only=True)
    assert second['proposal'] == proposal and not second['test_only']
    assert unexecuted['status'] == second['status'] == 'recommended'
    holdout['rule_decision_id'] = second['id']
    obs['fresh'] = False
    assert register(4)['status'] == 'capture_invalid'
    obs['fresh'] = True
    assert not bench.hand_bench.hand.sent and not bench.trials.current
    with pytest.raises(ValueError, match='重新登记'):
        bench.action('trial_start', dict(holdout, rule_decision_id=None))
    with pytest.raises(ValueError, match='成功判据已改变'):
        bench.trials.check_rule_decision(dict(holdout, criterion='changed'), obs, bench.hand_bench)
    with pytest.raises(ValueError, match='模板.*已改变'):
        bench.trials.check_rule_decision(dict(holdout, template='wrong'), obs, bench.hand_bench)

    # A prior preview cannot authorize a changed observation or override the current baseline.
    plan = bench.action('physical_preview', dict(holdout, name='pinch'))['plan']
    obs['bbox'] = [10, 10, 40, 10]
    with pytest.raises(ValueError, match='轮廓宽高比'):
        bench.action('physical_start', dict(holdout, confirmed=True, reviewed=plan))
    assert not bench.trials.current and not bench.hand_bench.hand.sent
    obs['bbox'] = [10, 10, 20, 10]
    bench.hand_bench.hand.base['index'] = 101
    assert bench.action('trial_recommend', holdout)['template'] is None
    bench.hand_bench.hand.base['index'] = 100
    with pytest.raises(ValueError, match='仅支持'):
        bench.action('trial_start', dict(holdout, policy='llm'))
    with pytest.raises(ValueError, match='有效的实物试验模式'):
        bench.action('trial_start', dict(holdout, trial_mode='typo'))

    fixed = bench.action('trial_start', dict(holdout, policy='fixed'))['trial']
    assert fixed['trial_mode'] == 'holdout' and 'rule_recommendation' not in fixed
    bench.trials.event('position_confirmed', {'template': 'pinch'})
    bench.action('trial_finish', {'id':fixed['id'], 'outcome': 'success'})
    rule = bench.action('trial_start', holdout)['trial']
    assert rule['trial_mode'] == 'holdout' and rule['rule_recommendation'] == proposal
    assert rule['rule_decision_id'] == second['id']
    assert next(e['data'] for e in rule['events'] if e['kind'] == 'rule_proposal') == proposal
    bench.trials.event('position_confirmed', {'template': 'pinch'})
    bench.action('trial_finish', {'id':rule['id'], 'outcome': 'failure', 'dropped': True})
    with pytest.raises(ValueError, match='已关联'):
        bench.action('trial_start', holdout)
    reopened = Trials(bench.trials.root)
    assert reopened.register_rule_decision(dict(holdout, request_id=first['id']), obs, bench.hand_bench) == first
    with pytest.raises(ValueError, match='已关联'):
        reopened.check_rule_decision(holdout, obs, bench.hand_bench)
    save(8, 'A', policy='rule', trial_mode='holdout', state='unknown', events=[])
    test_id = save(9, 'A', policy='rule', trial_mode='holdout', test_only=True)

    review = bench.action('trial_evaluate_holdout', {'object_id': 'A'})
    assert {row['id'] for row in review['replay']} >= {legacy, ordinary, other_placement}
    groups = {g['trial_mode']: g for g in review['comparison'] if g['condition'] == 'desk'}
    assert set(groups) == {None, 'ordinary', 'holdout'}
    assert groups[None]['fixed']['ids'] == [legacy] and groups['ordinary']['fixed']['ids'] == [ordinary]
    assert groups['holdout']['fixed']['ids'] == [fixed['id']]
    assert groups['holdout']['rule']['ids'] == [rule['id']] and groups['holdout']['rule']['dropped'] == 1
    field = next(group for group in review['field_rule'] if group['condition'] == 'desk')
    assert (field['refused'], field['valid'], field['executed']) == (1, 3, dict(success=0, total=1, ids=[rule['id']]))
    rows = {row['id']: row for row in field['decisions']}
    assert rows[unexecuted['id']]['trial_id'] is None
    assert rows[second['id']]['trial_id'] == rule['id'] and rows[second['id']]['trial_state'] == 'failure'
    report = bench.action('trial_report', {})
    assert sum(g['total'] for g in report['groups'] if g['object_id'] == 'A' and g['trial_mode'] == 'holdout') == 2
    isolated = bench.action('trial_evaluate_holdout', {'object_id': 'A', 'test_only': True})
    assert isolated['comparison'][0]['rule']['ids'] == [test_id]
    assert not isolated['field_rule'][0]['decisions']


def test_trial_review_read_only_with_interrupted_relocated_evidence(bench, tmp_path, monkeypatch):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    def unexpected(*args, **kwargs):
        raise AssertionError('trial history called live hardware')

    monkeypatch.setattr(bench.hand_bench, 'action', unexpected)
    monkeypatch.setattr(bench, '_agent_observation', unexpected)
    monkeypatch.setattr(bench, 'start', unexpected)
    monkeypatch.setattr('object_grasp.app.serial_ports', unexpected)
    ident, legacy_id, real_id = ('20261128_130000_11010101', '20261128_130000_11010102',
                                '20261128_130000_11010103')
    doc = dict(id=ident, state='running', policy='fixed', test_only=True, events=[
        dict(kind='recordings', data={'single': str(tmp_path / 'old_location')}),
        dict(kind='hand_play', elapsed_s=1, data={'name': 'pinch'})])
    path = bench.trials.root / ident / 'trial.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(doc), encoding='utf-8')
    legacy = bench.trials.root / legacy_id / 'trial.json'
    legacy.parent.mkdir()
    legacy.write_text('{"object_id":"legacy"}', encoding='utf-8')
    real = bench.trials.root / real_id / 'trial.json'
    real.parent.mkdir()
    real.write_text(json.dumps(dict(id=real_id, object_id='real', condition='desk', criterion='hold',
                                    policy='fixed', state='success', dropped=False, retries=0, duration_s=2)),
                    encoding='utf-8')
    completed_test = bench.trials.root / '20261128_130000_11010104' / 'trial.json'
    completed_test.parent.mkdir()
    completed_test.write_text(json.dumps(dict(json.loads(real.read_text(encoding='utf-8')),
                                              id=completed_test.parent.name, test_only=True)), encoding='utf-8')
    recorder = FrameRecording(path.parent / 'single', 'video', 20.)
    frame = np.full((80, 100, 3), 31, np.uint8)
    recorder.write(frame, 4., '', 1, 1)
    recorder.close()
    (recorder.folder / 'frames.jsonl').rename(recorder.folder / 'missing-index-fixture.txt')

    listed = bench.action('trial_report', {})
    assert {row['id']: row['state'] for row in listed['recent']}[ident] == 'unfinished'
    assert any(row['id'] == legacy_id for row in listed['recent'])
    assert listed['groups'][0]['total'] == 1 and len(listed['groups']) == 1
    assert [row['id'] for row in bench.trials.records()] == [real_id]
    result = bench.action('trial_record', {'id': ident})
    assert result['review']['state'] == 'unfinished'
    assert result['trial'] == doc
    assert result['review']['recordings']['single']['frames.avi']
    assert not result['review']['recordings']['single']['frames.jsonl']
    original = path.read_bytes()
    destination = tmp_path / 'TEST_ONLY_export.json'
    assert export_trial_record(result, destination, bench.trials.root) == destination
    exported = json.loads(destination.read_text(encoding='utf-8'))
    assert exported['trial_id'] == ident and exported['state'] == 'unfinished'
    assert exported['trial'] == doc and exported['test_only'] is True
    assert exported['execution'] == {'recorded_dispatches': 1, 'recorded_arrivals': 0}
    assert exported['operator_result'] == {'outcome': None, 'dropped': None, 'notes': None}
    assert exported['recording_evidence'] == {
        'roles': result['review']['recordings'], 'action_frame_alignment': None,
    }
    saved = destination.read_bytes()
    with pytest.raises(ValueError, match='文件已存在'):
        export_trial_record(result, destination, bench.trials.root)
    with pytest.raises(ValueError, match='试验库之外'):
        export_trial_record(result, path, bench.trials.root)
    assert path.read_bytes() == original and destination.read_bytes() == saved
    assert bench.action('trial_record', {'id': legacy_id})['review']['id'] == legacy_id
    review = RecordingReview(tmp_path / 'review')
    report = review.dispatch('inspect', {'path': result['review']['path']})['inspection']
    assert not report['can_annotate'] and not report['pairs']
    assert report['roles']['single']['decoded_frames'] == 1
    png = review.evidence_image(report['evidence_id'], 0, 'single')
    assert np.array_equal(cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR), frame)
    with pytest.raises(ValueError, match='找不到该帧'):
        review.evidence_image(report['evidence_id'], 1, 'single')
    assert bench.trials.current is None and json.loads(path.read_text(encoding='utf-8')) == doc
    assert not (tmp_path / 'review').exists()


def test_leave_one_object_replay_isolated_from_truth_and_execution(bench, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError('replay must use saved observations and no hardware')

    monkeypatch.setattr(bench.hand_bench, 'action', unexpected)
    monkeypatch.setattr(bench, '_agent_observation', unexpected)
    paths = []

    def save(obj, *, condition='desk', criterion='hold', appearance=.15, material='paper',
             policy='fixed', state='success', template='pinch', width=20, dispatched=True, **extra):
        ident = f'20261128_190000_{len(paths)+1:08x}'
        doc = dict(id=ident, object_id=obj, test_only=True, condition=condition, criterion=criterion, policy=policy,
                   state=state, template=template, material=material, dropped=False, duration_s=2, retries=0,
                   observation=dict(fresh=True, role='palm', detector='hsv', target_id='red',
                                    appearance=[appearance]*6, bbox=[0, 0, width, 10]),
                   servo_baseline={'index': 100, 'thumb_tip': 200}, target_offsets={'index': 30, 'thumb_tip': 40},
                   events=[dict(kind='hand_play', data={'name': template})] if dispatched else [])
        doc.update(extra)
        path = bench.trials.root / ident / 'trial.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(doc), encoding='utf-8')
        paths.append(path)
        return doc

    save('TEST_ONLY leak', condition='start A')
    save('TEST_ONLY leak', condition='start B')
    save('TEST_ONLY leak', condition='start A')
    save('TEST_ONLY peer A', appearance=.10, width=18)
    save('TEST_ONLY peer B', appearance=.20, width=22)
    save('TEST_ONLY peer C', appearance=.85, material='metal', state='failure')
    fixed = save('TEST_ONLY comparison', material='wrong material', appearance=.16, template='actual other template')
    rule = save('TEST_ONLY comparison', policy='rule', state='failure', dropped=True)
    save('TEST_ONLY comparison', policy='rule', state='unknown', dropped=None)
    save('TEST_ONLY comparison', policy='rule', state='unknown', dispatched=False)
    save('TEST_ONLY comparison', policy='rule', state='success', criterion='hold longer')
    save('TEST_ONLY fixed only')
    # Real-scope records and TEST_ONLY rows must never cross into one another.
    save('TEST_ONLY comparison', test_only=False, state='unknown', dispatched=False)
    save('TEST_ONLY legacy', observation={'fresh': True, 'role': 'palm'}, servo_baseline=None)
    originals = [p.read_bytes() for p in paths]

    def review(name, test_only=True):
        return bench.action('trial_evaluate_holdout', dict(object_id='TEST_ONLY ' + name, test_only=test_only))

    leak = review('leak')
    assert len(leak['replay']) == 3
    assert all(row['proposal']['template'] is None and '没有其他物体' in row['reason'] for row in leak['replay'])
    assert all(group['rule']['total'] == 0 for group in leak['comparison'])

    comparison = review('comparison')
    proposals = {row['id']: row['proposal'] for row in comparison['replay']}
    assert fixed['id'] in proposals and rule['id'] in proposals
    result = proposals[fixed['id']]
    assert result['template'] == 'pinch' and result['visual_material_candidate'] == 'paper'
    assert result['fingers'] == ['拇指', '食指']
    assert result['evidence']['pinch'] == [3, 3]
    main = next(group for group in comparison['comparison'] if group['criterion'] == 'hold')
    assert (main['fixed']['success'], main['fixed']['total']) == (1, 1)
    assert (main['rule']['success'], main['rule']['total'], main['rule']['unknown'],
            main['rule']['dropped'], main['rule']['drop_unknown']) == (0, 2, 1, 1, 1)
    other = next(group for group in comparison['comparison'] if group['criterion'] == 'hold longer')
    assert other['fixed']['total'] == 0 and other['rule']['success'] == 1
    assert review('fixed only')['comparison'][0]['rule']['total'] == 0
    assert review('fixed only')['replay'][0]['proposal']['template'] == 'pinch'
    assert set(review('legacy')['replay'][0]['gaps']) == {'检测器', '外观特征', '目标轮廓宽高', '控制器基准'}
    assert review('comparison', False)['comparison'] == []
    assert len(review('comparison', False)['replay']) == 1
    listed = bench.action('trial_evaluation_objects', {})['objects']
    assert [row['count'] for row in listed if row['object_id'] == 'TEST_ONLY comparison'] == [1, 5]
    assert len(bench.action('trial_report', {})['groups']) == 1
    assert [p.read_bytes() for p in paths] == originals


def test_portable_bundle_relocates_recordings_and_preserves_source(bench, tmp_path, monkeypatch):
    from zipfile import ZipFile
    from object_grasp.trials import trial_recording_paths

    ident = '20261128_100000_000000ff'
    folder = bench.trials.root / ident
    (folder / 'palm').mkdir(parents=True)
    (folder / 'palm/frames.avi').write_bytes(b'TEST_ONLY video bytes')
    doc = dict(id=ident, state='failure', test_only=True, events=[
        dict(kind='recordings', data={'palm':str(folder / 'palm'), 'elbow':str(tmp_path / 'missing-elbow')}),
    ])
    original = json.dumps(doc).encode()
    (folder / 'trial.json').write_bytes(original)
    snap = bench.trials.review(ident)
    output = tmp_path / 'test.zip'
    with pytest.raises(ValueError):
        export_trial_bundle(snap, folder / 'bad.zip', bench.trials.root)
    with pytest.raises(ValueError, match='结束'):
        export_trial_bundle(dict(snap, review=dict(snap['review'], state='running')), output, bench.trials.root)
    export_trial_bundle(snap, output, bench.trials.root)
    with ZipFile(output) as archive:
        assert archive.testzip() is None
        assert archive.read('original_trial.json') == original
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['test_only'] and manifest['included'] == ['palm/frames.avi']
        assert 'elbow/frames.avi' in manifest['missing']
        archive.extractall(tmp_path / 'relocated')
    relocated = tmp_path / 'relocated'
    paths = trial_recording_paths(relocated, json.loads((relocated / 'trial.json').read_bytes()))
    assert paths == {role:relocated / role for role in ('palm','elbow')}
    assert (paths['palm'] / 'frames.avi').read_bytes() == b'TEST_ONLY video bytes'
    assert (folder / 'trial.json').read_bytes() == original
    with pytest.raises(ValueError, match='已存在'):
        export_trial_bundle(snap, output, bench.trials.root)

    # A different writer can finish after the initial existence check.
    competing_output = tmp_path / 'late_TEST_ONLY.zip'
    saved = output.read_bytes()
    write_member = ZipFile.writestr

    def create_competing_zip(archive, name, data, *args, **kwargs):
        result = write_member(archive, name, data, *args, **kwargs)
        if name == 'manifest.json':
            with competing_output.open('xb') as stream:
                stream.write(saved)
        return result

    monkeypatch.setattr(ZipFile, 'writestr', create_competing_zip)
    with pytest.raises(ValueError, match='已存在'):
        export_trial_bundle(snap, competing_output, bench.trials.root)
    assert competing_output.read_bytes() == saved
    assert not list(tmp_path.glob('.trial-export-*.tmp'))


@pytest.mark.parametrize('copying_role', ('palm', 'elbow'))
def test_portable_bundle_rejects_recording_change(bench, tmp_path, monkeypatch, copying_role):
    import shutil
    from zipfile import ZipFile
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    ident = '20261128_100000_000000ee'
    folder = bench.trials.root / ident
    roles = ('palm', 'elbow')
    for role in roles:
        writer = FrameRecording(folder / role, 'video', 20.)
        writer.write(np.zeros((60, 80, 3), np.uint8), 0, 'TEST_ONLY', 0, 1)
        writer.close('TEST_ONLY')
    original = json.dumps(dict(id=ident, state='success', test_only=True, events=[
        dict(kind='capture_settings', data=dict(
            window_ms=100, roles={role: dict(source='video', detector='hsv') for role in roles})),
        dict(kind='recordings', data={role: str(folder / role) for role in roles}),
    ])).encode()
    (folder / 'trial.json').write_bytes(original)
    snapshot = bench.trials.review(ident)
    output = tmp_path / 'TEST_ONLY.zip'
    palm_video = folder / 'palm/frames.avi'
    copying_video = folder / copying_role / 'frames.avi'
    copy = shutil.copyfileobj
    published_during_copy = []

    def change_video_during_copy(source, target, length=0):
        if Path(source.name) == copying_video:
            target.write(source.read(64))
            published_during_copy.append(output.exists())
            with palm_video.open('ab') as stream:
                stream.write(b'TEST_ONLY change during export')
        copy(source, target, length)

    error = None
    with monkeypatch.context() as patch:
        patch.setattr(shutil, 'copyfileobj', change_video_during_copy)
        try:
            export_trial_bundle(snapshot, output, bench.trials.root)
        except ValueError as exc:
            error = str(exc)
    assert (error is not None, output.exists(), published_during_copy) == (True, False, [False])
    assert '录像发生变化' in error
    assert sorted(p.name for p in tmp_path.iterdir()) == ['logs']

    export_trial_bundle(snapshot, output, bench.trials.root)
    saved = output.read_bytes()
    with pytest.raises(ValueError, match='已存在'):
        export_trial_bundle(snapshot, output, bench.trials.root)
    assert output.read_bytes() == saved

    extracted = tmp_path / 'relocated_TEST_ONLY'
    with ZipFile(output) as archive:
        assert archive.testzip() is None
        assert archive.read('original_trial.json') == original
        assert archive.read('palm/frames.avi') == palm_video.read_bytes()
        manifest = json.loads(archive.read('manifest.json'))
        assert len(manifest['included']) == 6 and manifest['missing'] == []
        archive.extractall(extracted)
    portable = json.loads((extracted / 'trial.json').read_bytes())
    assert portable['events'][1]['data'] == {role: role for role in roles}
    service = RecordingReview(tmp_path / 'review')
    inspection = service.dispatch('inspect', dict(path=str(extracted / 'trial.json')))['inspection']
    assert inspection['can_annotate'] and inspection['within_window'] == 1
    assert (folder / 'trial.json').read_bytes() == original


def test_trial_read_issues_refresh_without_affecting_policy_comparison(bench):
    good, broken, mismatch = [f'20261129_110000_{i:08x}' for i in range(1, 4)]
    paths = {ident: bench.trials.root / ident / 'trial.json' for ident in (good, broken, mismatch)}
    for path in paths.values():
        path.parent.mkdir(parents=True)
    valid = dict(id=good, object_id='TEST_ONLY cup', condition='upright', criterion='hold',
                 trial_mode='ordinary', policy='fixed', state='success', test_only=True)
    content = json.dumps(valid).encode('utf-8')
    paths[good].write_bytes(content)
    test_report = bench.action('trial_policy_comparison', {'scope': 'test_only'})
    official_report = bench.action('trial_policy_comparison', {'scope': 'official'})
    assert test_report['groups'][0]['success'] == test_report['groups'][0]['total'] == 1
    assert test_report['skipped'] == official_report['skipped'] == 0

    truncated = b'{"test_only":'
    paths[broken].write_bytes(truncated)
    paths[mismatch].write_bytes(content)
    report = bench.action('trial_report', {})
    assert [row['id'] for row in report['recent']] == [good]
    assert report['read_issues'] == [
        {'id': mismatch, 'reason': '文件内编号与目录编号不一致'},
        {'id': broken, 'reason': 'JSON 无法解析（第 1 行，第 14 列）'},
    ]
    assert bench.action('trial_record', {'id': good})['trial'] == valid
    assert bench.action('trial_policy_comparison', {'scope': 'test_only'}) == test_report
    assert bench.action('trial_policy_comparison', {'scope': 'official'}) == official_report
    assert paths[broken].read_bytes() == truncated and paths[mismatch].read_bytes() == content

    legacy = {key: value for key, value in valid.items() if key != 'id'}
    paths[broken].write_text(json.dumps(legacy), encoding='utf-8')
    refreshed = bench.action('trial_report', {})
    assert [row['id'] for row in refreshed['recent']] == [broken, good]
    assert refreshed['read_issues'] == report['read_issues'][:1]
    assert bench.action('trial_record', {'id': broken})['trial'] == legacy


def test_holdout_decision_read_issues_refresh_without_counting_unreadable_files(bench):
    root = bench.trials.root / 'rule_decisions'
    root.mkdir(parents=True)
    good, broken, mismatch, incomplete, unknown_scope = [f'{i:032x}' for i in range(1, 6)]
    valid = dict(id=good, object_id='TEST_ONLY cup', condition='upright', criterion='hold',
                 created='2026-11-29T10:00:00+08:00', status='refused', test_only=True)
    corrupt = {
        broken: b'{"test_only":',
        mismatch: json.dumps(dict(valid, test_only=False)).encode(),
        incomplete: json.dumps(dict(valid, id=incomplete, criterion='')).encode(),
        unknown_scope: json.dumps(dict(valid, id=unknown_scope, test_only=None)).encode(),
    }

    def path(ident):
        return root / (ident + '.json')

    for ident, content in corrupt.items():
        path(ident).write_bytes(content)
    listing = bench.action('trial_evaluation_objects', {})
    assert listing['objects'] == []
    assert listing['decision_read_issues'] == [
        dict(filename=path(broken).name, reason='JSON 无法解析（第 1 行，第 14 列）'),
        dict(filename=path(mismatch).name, reason='文件内编号与文件名不一致'),
        dict(filename=path(incomplete).name, reason='缺少或无效的必填字段：成功判据（criterion）'),
        dict(filename=path(unknown_scope).name, reason='资料归属未记录或无效（test_only）'),
    ]

    path(good).write_text(json.dumps(valid), encoding='utf-8')
    assert bench.action('trial_review_rule_decision', {'id': good})['decision'] == valid
    args = {'object_id': valid['object_id'], 'test_only': True}

    def statistics():
        group, = bench.action('trial_evaluate_holdout', args)['field_rule']
        return group['refused'], group['valid'], group['executed']['total'], [row['id'] for row in group['decisions']]

    assert statistics() == (1, 1, 0, [good])
    with pytest.raises(ValueError, match='找不到该物体'):
        bench.action('trial_evaluate_holdout', dict(args, test_only=False))
    assert {ident: path(ident).read_bytes() for ident in corrupt} == corrupt

    path(broken).write_text(json.dumps(dict(valid, id=broken)), encoding='utf-8')
    refreshed = bench.action('trial_evaluation_objects', {})
    assert refreshed['decision_read_issues'] == listing['decision_read_issues'][1:]
    assert refreshed['objects'] == [dict(object_id=valid['object_id'], test_only=True, count=0, decision_count=2)]
    assert statistics() == (2, 2, 0, [good, broken])
    assert all(path(ident).read_bytes() == corrupt[ident] for ident in (mismatch, incomplete, unknown_scope))


def test_rule_decision_uses_same_validation_in_list_review_and_registration(bench):
    root = bench.trials.root / 'rule_decisions'
    root.mkdir(parents=True)
    good, no_time, no_scope, invalid_scope, truncated = [f'{i:032x}' for i in range(1, 6)]
    bad_id = 'A' * 32
    valid = dict(id=good, object_id='TEST_ONLY cup', condition='upright', criterion='hold',
                 status='refused', created='2026-11-29T10:00:00+08:00', test_only=True)
    fixtures = {
        good: valid,
        no_time: {k: v for k, v in valid.items() if k != 'created'},
        no_scope: {k: v for k, v in valid.items() if k != 'test_only'},
        invalid_scope: dict(valid, test_only=1),
        truncated: None,
        bad_id: valid,
    }
    reasons = {
        no_time: '缺少或无效的必填字段：登记时间（created）',
        no_scope: '资料归属未记录或无效（test_only）',
        invalid_scope: '资料归属未记录或无效（test_only）',
        truncated: 'JSON 无法解析（第 1 行，第 2 列）',
        bad_id: '判定编号须为 32 位小写十六进制（0-9、a-f），请核对编号或重新登记',
    }
    paths = {ident: root / f'{ident}.json' for ident in fixtures}
    for ident, doc in fixtures.items():
        paths[ident].write_text(json.dumps(dict(doc, id=ident)) if doc is not None else '{', encoding='utf-8')
    original = {ident: path.read_bytes() for ident, path in paths.items()}
    scope = dict(object_id=valid['object_id'], test_only=True)
    inputs = dict(object_id=valid['object_id'], condition=valid['condition'], criterion=valid['criterion'],
                  policy='rule', trial_mode='holdout')
    listing = bench.action('trial_evaluation_objects', {})
    assert listing['objects'] == [dict(scope, count=0, decision_count=1)]
    assert {row['filename']: row['reason'] for row in listing['decision_read_issues']} == {
        paths[ident].name: reason for ident, reason in reasons.items()
    }
    for ident, reason in reasons.items():
        with pytest.raises(ValueError) as review_error:
            bench.action('trial_review_rule_decision', {'id': ident})
        with pytest.raises(ValueError) as register_error:
            bench.action('trial_register_rule_decision', dict(inputs, request_id=ident))
        assert str(review_error.value) == str(register_error.value) == reason

    assert bench.action('trial_register_rule_decision', dict(inputs, request_id=good))['decision'] == valid
    assert bench.action('trial_review_rule_decision', {'id': good}) == {'decision': valid, 'trial': None}
    with pytest.raises(ValueError, match='已用于其他条件'):
        bench.action('trial_register_rule_decision', dict(inputs, request_id=good, condition='different'))
    assert bench.action('trial_evaluation_objects', {}) == listing
    group, = bench.action('trial_evaluate_holdout', scope)['field_rule']
    assert (group['refused'], group['valid'], group['executed']['total']) == (1, 1, 0)
    with pytest.raises(ValueError, match='找不到该物体'):
        bench.action('trial_evaluate_holdout', dict(scope, test_only=False))
    assert {path.name: path.read_bytes() for path in root.glob('*.json')} == {
        paths[ident].name: contents for ident, contents in original.items()
    }


def test_policy_comparison_scopes_groups_and_evidence(bench):
    def record(number, **changes):
        ident = f'20261128_100000_{number:08x}'
        doc = dict(id=ident, object_id='A', condition='upright', criterion='hold', trial_mode='ordinary',
                   policy='fixed', state='success', retries=0, duration_s=2, dropped=False, test_only=True)
        doc.update(changes)
        path = bench.trials.root / ident / 'trial.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(doc), encoding='utf-8')
        return ident

    first = record(1, operator_interventions=0)
    second = record(2, state='unknown', dropped=True, duration_s=4, retries=2)
    record(3, policy='llm', state='failure')
    record(4, policy='rule', criterion='lift')
    record(5, trial_mode=None)
    no_execution = record(6, trial_mode='holdout', template='pose')
    running = record(7, state='running')
    incomplete = record(8, retries=None, duration_s=None)
    official = record(9, test_only=False)
    record(10, condition='sideways')
    record(11, object_id='B')
    record(12, trial_mode='holdout', template='pose', events=[{'kind':'hand_play', 'data':{'name':'pose'}}])
    bad_retries = record(13, retries=-1)
    bad_duration = record(14, duration_s=True)
    bad_drop = record(15, dropped=0)
    old = record(16, test_only=False, condition='legacy')
    old_path = bench.trials.root / old / 'trial.json'
    old_doc = json.loads(old_path.read_bytes())
    for key in ('dropped', 'retries', 'duration_s'):
        del old_doc[key]
    old_path.write_text(json.dumps(old_doc), encoding='utf-8')
    no_criterion = record(17, criterion=None)
    unsupported_holdout = record(18, trial_mode='holdout', policy='llm')
    no_dispatch = record(19, confirmed_command_count=0)
    formal_invalid = record(20, test_only=False, object_id='')

    formal_report = bench.action('trial_policy_comparison', {})
    assert formal_report['exclusions'] == [{'id': formal_invalid, 'reasons': ['物体编号缺失或无效']}]
    assert formal_report['skipped'] == 1
    formal = formal_report['groups']
    assert {i for g in formal for i in g['ids']} == {official, old}
    legacy = next(g for g in formal if old in g['ids'])
    assert legacy['success'] == legacy['total'] == 1
    for key in ('dropped', 'retries', 'duration_s', 'mean_duration_s', 'interventions'):
        assert legacy[key] is None
    for key in ('dropped_recorded', 'retries_recorded', 'duration_recorded', 'interventions_recorded'):
        assert legacy[key] == 0
    assert {g['condition'] for g in bench.trials.report()['groups']} == {'upright', 'legacy'}
    report = bench.action('trial_policy_comparison', {'scope':'test_only'})
    assert report['skipped'] == len(report['exclusions']) == 8 and len(report['groups']) == 7
    assert {row['id']: row['reasons'] for row in report['exclusions']} == {
        no_execution: ['留出试验缺少执行证据'],
        running: ['试验尚未结束或结局无效'],
        bad_retries: ['重试次数无效'],
        bad_duration: ['耗时记录无效'],
        bad_drop: ['掉落记录无效'],
        no_criterion: ['成功判据缺失或无效'],
        unsupported_holdout: ['留出试验只纳入固定模板或规则选指'],
        no_dispatch: ['缺少执行证据'],
    }
    group = next(g for g in report['groups'] if first in g['ids'])
    assert set(group['ids']) == {first, second, incomplete}
    assert (group['dropped_recorded'], group['retries_recorded'], group['duration_recorded']) == (3, 2, 2)
    assert (group['interventions'], group['interventions_recorded']) == (0, 1)
    assert [group[k] for k in ('success', 'total', 'failure', 'unknown', 'dropped', 'retries', 'mean_duration_s')] == [2, 3, 0, 1, 1, 2, 3]
    assert bench.action('trial_record', {'id': second})['trial']['state'] == 'unknown'
    with pytest.raises(ValueError):
        bench.action('trial_policy_comparison', {'scope':'all'})


def test_material_candidate_excludes_query_object_and_abstains():
    def trial(name, label, feature):
        return dict(object_id=name,material=label,state='success',condition='desk',observation={'appearance':[feature]*6})
    data=[trial('a','paper',.1),trial('b','paper',.2),trial('c','wood',.8),trial('query','wood',.15)]
    assert material_candidate(data,{'appearance':[.15]*6},'query','desk')=='paper'
    assert material_candidate(data,{'appearance':[.5]*6},'query','desk') is None
    assert material_candidate(data,{'appearance':[.15]*6},'query','night') is None


def test_reobserve_and_model_retry_budget(bench, monkeypatch):
    frame = feed(bench)
    bench.action('hand_connect', {'port':'FAKE'})
    bench.action('hand_capture', {'name':'pose', 'fingers':['index']})
    args = dict(object_id='cup', condition='desk', criterion='held', template='pose', policy='llm', retry_limit=1)
    replies = []
    def suggest(scene, poses, feedback, retry_allowed):
        replies.append((list(poses), retry_allowed))
        return dict(action='retry' if retry_allowed else 'use_template', template='pose', reason='fixture')
    monkeypatch.setattr(bench.llm, 'plan_template', suggest)
    bench.action('trial_model_plan', args)
    ident = bench.action('trial_start', args)['trial']['id']
    bench._ingest(np.zeros_like(frame), time.monotonic())
    feed(bench)
    with pytest.raises(ValueError, match='目标已变化'):
        bench.action('hand_play', {'name':'pose', 'confirmed':True})
    bench.action('trial_reobserve', {'id':ident, 'confirmed':True})
    with pytest.raises(ValueError, match='模型建议'):
        bench.action('hand_play', {'name':'pose', 'confirmed':True})
    for _ in range(2):
        bench.action('trial_model_plan', args)
        bench._ingest(frame.copy(), time.monotonic())
        bench.action('hand_play', {'name':'pose', 'confirmed':True})
        deadline = time.monotonic()+2
        while not any(e['kind']=='position_confirmed' for e in bench.trials.current['events'][-1:]):
            assert time.monotonic()<deadline
            time.sleep(.02)
    with pytest.raises(ValueError, match='重试上限'):
        bench.action('hand_play', {'name':'pose', 'confirmed':True})
    record = bench.action('trial_finish', {'id':ident, 'outcome':'success'})['trial']
    assert replies[-1] == (['pose'], True)
    assert record['retries'] == 1 and record['confirmed_command_count'] == 2
    assert 'latest_observation' in record


def test_lost_page_cancels_only_its_pending_hand_command(bench):
    bench.action('hand_connect', {'port':'FAKE'})
    bench.action('hand_capture', {'name':'pose'})
    bench.action('hand_play', {'name':'pose', 'confirmed':True, 'owner':'operator'})
    bench.action('hand_owner_left', {'owner':'other'})
    assert bench.hand_bench.pending
    bench.action('hand_owner_left', {'owner':'operator'})
    assert bench.hand_bench.latched and bench.hand_bench.hand.stops == 1


def test_template_schema_rejects_fabricated_output_and_stale_scene(bench, monkeypatch):
    from object_grasp.actions.contract import ActionError
    scene = {'objects':[{'id':'cup'}]}
    def reply(obj):
        return {'choices':[{'message':{'content':json.dumps(obj)}}]}
    monkeypatch.setattr(bench.llm, '_post', lambda payload: reply(dict(action='retry', template='madeup', reason='x')))
    with pytest.raises(ActionError):
        bench.llm.plan_template(scene, {'pose':{}}, {}, True)
    monkeypatch.setattr(bench.llm, '_post', lambda payload: reply(dict(action='use_template', template='pose', reason='x')))
    with pytest.raises(ActionError):
        bench.llm.plan_template(scene, {'pose':{}}, {}, True)
    frame = feed(bench)
    bench.action('hand_connect', {'port':'FAKE'})
    bench.action('hand_capture', {'name':'pose'})
    def change_scene(*args):
        bench._ingest(np.zeros_like(frame), time.monotonic())
        return dict(action='use_template', template='pose', reason='fixture')
    monkeypatch.setattr(bench.llm, 'plan_template', change_scene)
    with pytest.raises(ValueError, match='已改变'):
        bench.action('trial_model_plan', {'criterion':'held','object_id':'cup'})
    assert bench.template_decision is None and not bench.hand_bench.hand.sent


def test_recording_scoring_uses_frame_times_and_counts_missing_predictions(tmp_path):
    from object_grasp.recording import FrameRecording
    from tools.score_grasp_recording import make_labels, score
    roles = {}
    for role, offset, channel in [('elbow',0.,2),('palm',.16,1)]:
        rec = FrameRecording(tmp_path/role, 'video', 20.)
        roles[role] = {'source':'video', 'detector':'hsv'}
        for i in range(2):
            frame = np.zeros((80,100,3), np.uint8)
            if i == 0:
                frame[10:31,20:51,channel] = 255
            rec.write(frame, 1+i+offset, 'fixture', i+1, 1)
        rec.close('fixture')
    (tmp_path/'session.json').write_text(json.dumps(dict(window_ms=100, roles=roles)), encoding='utf8')
    labels = make_labels(tmp_path, 2)
    with pytest.raises(ValueError, match='填写人工真值'):
        score(tmp_path, labels)
    for pair in labels['pairs']:
        pair['elbow']['target_px'] = [35,20]
        pair['palm']['target_px'] = None
    report = score(tmp_path, labels)
    assert report['within_window'] == 0
    assert report['metrics']['palm']['false_positive'] == 1
    elbow = report['metrics']['elbow']
    assert elbow['misses'] == 1 and elbow['errors']['target_px'] == dict(labelled=2, measured=1, mean=0, maximum=0)


@pytest.mark.parametrize('palm_stamps, frame, delta, within', [
    ((1.01,), 0, 10., True),
    ((.99,), 0, 10., True),
    ((.999, 1.001), 0, 1., True),
    ((.999, 1.000999), 1, .999, True),
    ((1.010001,), 0, 10.001, False),
    ((1.0100001,), 0, 10., False),
    ((.999, .999, 1.001), 0, 1., True),
], ids=['boundary', 'before', 'tied', 'nearer', 'outside', 'display-rounds-to-boundary', 'duplicate-earlier'])
def test_recording_pair_window_uses_original_timestamps(tmp_path, palm_stamps, frame, delta, within):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview
    from tools.score_grasp_recording import make_labels, score

    recording = tmp_path / 'recording_TEST_ONLY'
    timestamps = {'palm': palm_stamps, 'elbow': (1.,)}
    for role, stamps in timestamps.items():
        writer = FrameRecording(recording / role, 'video', 20.)
        for i, stamp in enumerate(stamps):
            writer.write(np.full((80, 100, 3), 25 + 50 * i, np.uint8), stamp, 'TEST_ONLY', i, 1)
        writer.close('TEST_ONLY')
    path = recording / 'session.json'
    path.write_text(json.dumps(dict(window_ms=10, roles={
        role: dict(source='video', detector='hsv') for role in timestamps
    })), encoding='utf-8')

    service = RecordingReview(tmp_path / 'reviews')
    inspection = service.dispatch('inspect', dict(path=str(path)))['inspection']
    assert (inspection['pairs'], inspection['within_window'], inspection['can_annotate']) == (1, int(within), within)
    labels = make_labels(recording, 1)
    pair = labels['pairs'][0]
    assert (pair['palm']['frame'], pair['elbow']['frame']) == (frame, 0)
    if within:
        review = service.dispatch('prepare', dict(path=str(path), count=1))['review']
        assert (review['frames']['palm']['number'], review['frames']['elbow']['number'], review['delta_ms']) == (frame, 0, delta)
        assert service.image(review['id'], 0, 'palm').startswith(b'\x89PNG')
    else:
        with pytest.raises(ValueError, match='先处理采后检查'):
            service.dispatch('prepare', dict(path=str(path), count=1))
    pair['palm']['target_px'] = None
    report = score(recording, labels)
    assert (report['within_window'], report['frames'][0]['delta_ms']) == (int(within), delta)
    assert report['frames'][0]['within_window'] is within

    if palm_stamps == (.999, 1.001):
        # A label made before the fix still refers to the later original frame.
        pair['palm']['frame'] = 1
        old_labels = tmp_path / 'legacy_labels_TEST_ONLY.json'
        old_labels.write_text(json.dumps(labels), encoding='utf-8')
        review = service.dispatch('import', dict(path=str(old_labels)))['review']
        result = service.dispatch('score', dict(id=review['id']))
        assert result['review']['frames']['palm']['number'] == review['frames']['palm']['number'] == 1
        saved = json.loads(Path(result['result']['path']).read_bytes())
        assert saved['frames'][0]['palm']['frame'] == 1


def test_recording_cli_exports_original_pairs_and_scores_labels(tmp_path):
    from object_grasp.recording import FrameRecording

    recording = tmp_path/'recording'
    session = dict(window_ms=100, roles={})
    # Different role dimensions, frame numbers, and contents make any frame swap observable.
    specs = {'palm': ((64, 96), (0.4, 1.16, 2.04, 3.12), 1, {1, 2}),
             'elbow': ((80, 100), (1., 2., 3.), 2, {0, 2})}
    for role, (shape, stamps, channel, detected) in specs.items():
        rec = FrameRecording(recording/role, 'video', 20.)
        session['roles'][role] = dict(source='video', detector='hsv')
        for number, stamp in enumerate(stamps):
            frame = np.zeros((*shape, 3), np.uint8)
            frame[0, 0] = (number + 1, 0, 0)
            if number in detected:
                frame[10:31, 20:51, channel] = 255
            rec.write(frame, stamp, 'fixture', number + 1, 1)
        rec.close('fixture')
    (recording/'session.json').write_text(json.dumps(session), encoding='utf-8')

    script = Path(__file__).resolve().parents[1]/'tools/score_grasp_recording.py'
    plain_path = tmp_path/'plain_labels.json'
    labels_path = tmp_path/'labels.json'
    images = tmp_path/'双路原图'
    prepare = [sys.executable, str(script), '--prepare', str(recording), '--count', '3']
    subprocess.run([*prepare, '--out', str(plain_path)], check=True)
    subprocess.run([*prepare, '--out', str(labels_path), '--export-images', str(images)], check=True)
    plain = json.loads(plain_path.read_text(encoding='utf-8'))
    labels = json.loads(labels_path.read_text(encoding='utf-8'))
    expected = [(1, 0, 160.), (2, 1, 40.), (3, 2, 120.)]
    assert len(list(images.glob('*.png'))) == 6
    assert plain['recording'] == labels['recording']
    assert len(plain['pairs']) == len(labels['pairs']) == len(expected)
    for role, index in [('palm', 0), ('elbow', 1)]:
        original_frames = []
        cap = cv2.VideoCapture(str(recording/role/'frames.avi'))
        try:
            for _ in specs[role][1]:
                ok, frame = cap.read()
                assert ok
                original_frames.append(frame)
        finally:
            cap.release()
        for pair_id, (palm, elbow, delta) in enumerate(expected, start=1):
            number = (palm, elbow)[index]
            pair = labels['pairs'][pair_id-1]
            assert pair['delta_ms'] == delta
            assert plain['pairs'][pair_id-1] == {'palm': {'frame': palm}, 'elbow': {'frame': elbow}}
            image_path = images/f'pair_{pair_id:04d}_{role}_frame_{number:06d}.png'
            assert pair[role] == {'frame': number, 'image': str(image_path)}
            decoded = cv2.imdecode(np.frombuffer(image_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            assert decoded.shape == original_frames[number].shape == (*specs[role][0], 3)
            np.testing.assert_array_equal(decoded, original_frames[number])

    report_path = tmp_path/'report.json'
    score_cli = [sys.executable, str(script), '--out', str(report_path), '--labels']
    empty = subprocess.run([*score_cli, str(labels_path)], capture_output=True, text=True, encoding='utf-8',
                           env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    assert empty.returncode != 0 and '填写人工真值' in empty.stderr
    assert not report_path.exists()
    labels['pairs'][0]['palm']['target_px'] = None
    labels['pairs'][0]['elbow']['target_px'] = [35, 20]
    labels['pairs'][1]['elbow']['target_px'] = [35, 20]
    labels['pairs'][2]['palm']['target_px'] = None
    filled_path = tmp_path/'filled_labels.json'
    filled_path.write_text(json.dumps(labels, ensure_ascii=False, indent=2), encoding='utf-8')
    subprocess.run([*score_cli, str(filled_path)], check=True)
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert (report['pairs'], report['within_window']) == (3, 1)
    assert [row['delta_ms'] for row in report['frames']] == [160., 40., 120.]
    assert [row['palm']['candidates'] for row in report['frames']] == [1, 1, 0]
    center = {role: {key: value for key, value in data.items() if key != 'fingertips'}
              for role, data in report['metrics'].items()}
    assert center['palm'] == dict(labelled=2, visible=0, misses=0, false_positive=1,
                                  ambiguous=0, errors={},
                                  target_candidates=dict(visible=[0, 0, 0], invisible=[1, 1, 0], unlabelled=1))
    assert center['elbow'] == dict(labelled=2, visible=2, misses=1, false_positive=0,
                                   ambiguous=0,
                                   target_candidates=dict(visible=[1, 1, 0], invisible=[0, 0, 0], unlabelled=1),
                                   errors={'target_px':
                                       dict(labelled=2, measured=1, mean=0, maximum=0)})


@pytest.mark.parametrize('case', ('normal', 'trial', 'damaged_index', 'out_of_window', 'legacy',
                                 'missing_role', 'unreadable_video', 'mismatched_count', 'unknown_window'))
def test_recording_post_capture_check_before_annotations(tmp_path, case):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    folder = tmp_path / f'TEST_ONLY_{case}'
    session = dict(window_ms=125, roles={r: dict(source='video', detector='hsv') for r in ('palm', 'elbow')})
    for role, stamps, size in [('palm', (0, .125, .375), (160, 112)), ('elbow', (.0625, .25, .5, .75), (144, 104))]:
        if case == 'missing_role' and role == 'elbow':
            continue
        writer = FrameRecording(folder / role, 'video', 20.)
        for frame, stamp in enumerate(stamps):
            writer.write(np.zeros((size[1], size[0], 3), np.uint8),
                         stamp + (10 if case == 'out_of_window' and role == 'elbow' else 0),
                         'TEST_ONLY', frame, 1)
        writer.close('TEST_ONLY')
    if case == 'legacy':
        del session['roles']['palm']['source']
        index = folder / 'palm/frames.jsonl'
        rows = [json.loads(line) for line in index.read_text(encoding='utf-8').splitlines()]
        for row in rows:
            del row['source'], row['image_size']
        index.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    elif case == 'damaged_index':
        (folder / 'elbow/frames.jsonl').write_text('{broken\n', encoding='utf-8')
    elif case == 'unreadable_video':
        (folder / 'elbow/frames.avi').write_bytes(b'TEST_ONLY invalid video')
    elif case == 'mismatched_count':
        index = folder / 'elbow/frames.jsonl'
        rows = index.read_text(encoding='utf-8').splitlines()
        index.write_text('\n'.join(rows[:-1]) + '\n', encoding='utf-8')
    elif case == 'unknown_window':
        del session['window_ms']
    path = folder / ('trial.json' if case == 'trial' else 'session.json')
    metadata = session if case != 'trial' else {'events': [
        dict(kind='capture_settings', data=session),
        dict(kind='recordings', data={'palm': 'palm', 'elbow': 'elbow'}),
    ]}
    path.write_text(json.dumps(metadata), encoding='utf-8')
    reviews = tmp_path / 'review'
    service = RecordingReview(reviews)
    inspection = service.dispatch('inspect', dict(path=str(path)))['inspection']
    assert not reviews.exists()
    p, e = (inspection['roles'][role] for role in ('palm', 'elbow'))
    assert (p['size'], p['index_frames'], p['decoded_frames'], p['decode']) == ([160, 112], 3, 3, 'ok')
    assert p['source'] == (None if case == 'legacy' else 'video')
    assert p['calibration_group'] is None
    expectations = {
        'normal': (4, 3, 'ok', 4, 4),
        'trial': (4, 3, 'ok', 4, 4),
        'damaged_index': (0, 0, 'ok', None, 4),
        'out_of_window': (4, 0, 'ok', 4, 4),
        'legacy': (4, 3, 'ok', 4, 4),
        'missing_role': (0, 0, 'missing', None, None),
        'unreadable_video': (4, 3, 'failed', 4, 0),
        'mismatched_count': (3, 3, 'ok', 3, 4),
        'unknown_window': (4, None, 'ok', 4, 4),
    }
    assert (inspection['pairs'], inspection['within_window'], e['decode'], e['index_frames'],
            e['decoded_frames']) == expectations[case]
    assert inspection['can_annotate'] == (case in ('normal', 'trial', 'legacy'))
    if inspection['can_annotate']:
        review = service.dispatch('prepare', dict(path=str(path), count=2))['review']
        assert (review['total'], review['frames']['palm']['size'], review['delta_ms']) == (2, [160, 112], 62.5)
        assert review['frames']['palm']['source'] == p['source']
        assert service.image(review['id'], 0, 'palm').startswith(b'\x89PNG')
    else:
        assert e['issues'] or inspection['issues']
        with pytest.raises(ValueError, match='先处理采后检查'):
            service.dispatch('prepare', dict(path=str(path), count=2))
        assert not reviews.exists()


def test_fingertip_review_keeps_three_states_and_reports_missing_geometry(tmp_path):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    recording = tmp_path / 'TEST_ONLY'
    session = dict(window_ms=100, roles={})
    for role in ('palm', 'elbow'):
        session['roles'][role] = dict(source='video', detector='hsv')
        rec = FrameRecording(recording / role, 'video', 20.)
        for i in range(2):
            rec.write(np.zeros((60, 80, 3), np.uint8), i * .1, 'fixture', i + 1, 1)
        rec.close('fixture')
    (recording / 'session.json').write_text(json.dumps(session), encoding='utf-8')
    labels = dict(recording='TEST_ONLY', pairs=[
        dict(palm=dict(frame=0, fingertips_px=dict(index=[1, 2], ring=[4, 5])),
             elbow=dict(frame=0, fingertips_px=dict(index=[6, 7], middle=[9, 10]))),
        dict(palm=dict(frame=1), elbow=dict(frame=1)),
    ])
    legacy = tmp_path / 'labels.json'
    legacy.write_text(json.dumps(labels), encoding='utf-8')
    service = RecordingReview(tmp_path / 'reviews')
    review = service.dispatch('import', dict(path=str(legacy)))['review']
    def edit(role, field, **fields):
        return service.dispatch('label', dict(id=review['id'], index=0, role=role, field=field, **fields))

    edit('palm', 'index', point=[20, 30])
    edit('elbow', 'index', point=None)
    edit('elbow', 'middle')
    scene = dict(id=review['id'], index=0, role='elbow', scene='occlusion')
    service.dispatch('scene', scene)
    for changes in [dict(index=1), dict(role='palm'), dict(scene='invalid')]:
        with pytest.raises(ValueError):
            service.dispatch('scene', dict(scene, **changes))
    service = RecordingReview(service.folder)
    resumed = service.dispatch('resume', {})['review']
    assert (resumed['index'], resumed['role'], resumed['field']) == (0, 'elbow', 'middle')
    assert resumed['frames']['palm']['fingertips_px'] == dict(index=[20, 30], ring=[4, 5])
    assert resumed['frames']['elbow']['fingertips_px'] == dict(index=None)
    assert resumed['frames']['elbow']['scene'] == 'occlusion'
    assert json.loads(legacy.read_text(encoding='utf-8')) == labels

    report = service.dispatch('score', dict(id=review['id']))['result']
    occluded = next(g for g in report['scenes'] if g['scene'] == 'occlusion')
    assert (occluded['role'], occluded['samples'], occluded['unlabelled']) == ('elbow', 1, 1)
    assert service.dispatch('scene', dict(scene, scene=None))['result'] is None
    palm = report['metrics']['palm']['fingertips']['index']
    elbow = report['metrics']['elbow']['fingertips']['index']
    assert (palm['measured'], palm['visible'], palm['missed'], palm['mean']) == (0, 1, 1, None)
    assert (elbow['measured'], elbow['visible'], elbow['missed'], elbow['invisible']) == (0, 0, 0, 1)
    assert [(item['role'], item['finger'], item['index']) for item in report['failures']] == [
        ('palm', 'index', 0), ('palm', 'ring', 0),
    ]
    assert '几何绑定' in report['failures'][0]['detail']


def test_recording_review_can_score_insufficient_identity_without_target_points(tmp_path):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    recording = tmp_path / 'TEST_ONLY'
    roles = {role: dict(source='video', detector='hsv') for role in ('palm', 'elbow')}
    for role in roles:
        recorder = FrameRecording(recording / role, 'video', 20.)
        recorder.write(np.zeros((60, 80, 3), np.uint8), 1., 'TEST_ONLY', 1, 1)
        recorder.close('TEST_ONLY')
    session = recording / 'session.json'
    session.write_text(json.dumps(dict(window_ms=100, roles=roles)), encoding='utf-8')
    service = RecordingReview(tmp_path / 'reviews')
    state = service.dispatch('prepare', dict(path=str(session), count=1))['review']
    args = dict(id=state['id'], index=0)
    with pytest.raises(ValueError, match='分别点选'):
        service.dispatch('target_identity', dict(args, decision='same'))
    with pytest.raises(ValueError, match='有效的双路目标身份'):
        service.dispatch('target_identity', dict(args, decision=['invalid']))
    with pytest.raises(ValueError, match='当前帧已切换'):
        service.dispatch('target_identity', dict(args, index=1, decision='insufficient'))
    service.dispatch('target_identity', dict(args, decision='insufficient'))
    service.dispatch('score', args)

    service = RecordingReview(service.folder)
    result = service.dispatch('resume', {})
    assert result['review']['target_identity'] == 'insufficient'
    assert result['result']['target_identity'] == dict(
        counts=dict(same=0, different=0, insufficient=1, unlabelled=0),
        rows=[dict(index=0, decision='insufficient', palm_frame=0, elbow_frame=0)],
    )
    cleared = service.dispatch('target_identity', dict(args, decision=None))
    assert cleared['review']['target_identity'] is None and cleared['result'] is None
    with pytest.raises(ValueError, match='填写人工真值'):
        service.dispatch('score', args)


def test_axis_review_preserves_legacy_labels_and_scores_periodic_errors(tmp_path):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    recording = tmp_path / 'TEST_ONLY_axis'
    session = dict(window_ms=100, roles={})
    for role in ('palm', 'elbow'):
        session['roles'][role] = dict(source='video', detector='hsv')
        rec = FrameRecording(recording / role, 'video', 20.)
        frame = np.zeros((240, 420, 3), np.uint8)
        if role == 'palm':
            # A horizontal green contour is a predictable 0° detector result.
            frame[30:50, 20:100, 1] = 255
        rec.write(frame, 0, 'fixture', 1, 1)
        rec.close('fixture')
    (recording / 'session.json').write_text(json.dumps(session), encoding='utf-8')
    legacy = tmp_path / 'labels.json'
    labels = dict(recording=recording.name, pairs=[
        dict(palm=dict(frame=0, axis_deg=179, target_px=[60, 40], fingertips_px=dict(index=None), notes='keep'),
             elbow=dict(frame=0, axis_deg=90)),
    ])
    legacy.write_text(json.dumps(labels), encoding='utf-8')
    service = RecordingReview(tmp_path / 'reviews')
    review = service.dispatch('import', dict(path=str(legacy)))['review']
    assert review['frames']['palm']['axis_deg'] == 179
    assert 'axis_points_px' not in review['frames']['palm']

    def edit(role, **fields):
        return service.dispatch('label', dict(id=review['id'], index=0, role=role, field='axis', **fields))['review']

    with pytest.raises(ValueError, match='重合'):
        edit('palm', axis_points_px=[[0, 0], [0, 0]])
    with pytest.raises(ValueError, match='原图范围'):
        edit('palm', axis_points_px=[[0, 0], [420, 0]])
    assert service.dispatch('resume', {})['review']['frames']['palm']['axis_deg'] == 179
    report = service.dispatch('score', dict(id=review['id']))['result']
    assert report['metrics']['palm']['errors']['axis_deg'] == dict(labelled=1, measured=1, mean=1, maximum=1)
    assert report['metrics']['elbow']['errors']['axis_deg'] == dict(labelled=1, measured=0, mean=None, maximum=None)
    assert [(item['role'], item['index'], item['frame'], item['field']) for item in report['failures']] == [
        ('elbow', 0, 0, 'axis'),
    ]

    points = [[40, 40], [326, 45]]
    assert edit('palm', axis_points_px=points)['frames']['palm']['axis_deg'] == 1
    assert edit('palm', axis_points_px=points[::-1])['frames']['palm']['axis_deg'] == 1
    edit('elbow')
    saved = json.loads(Path(review['labels_path']).read_text(encoding='utf-8'))
    assert saved['pairs'][0] == dict(
        palm={**labels['pairs'][0]['palm'], 'axis_deg': 1, 'axis_points_px': points[::-1]}, elbow=dict(frame=0))
    assert json.loads(legacy.read_text(encoding='utf-8')) == labels
    assert RecordingReview(service.folder).dispatch('resume', {})['review']['field'] == 'axis'

    # 179° vs 1° uses the same measured contour and scoring path.
    from tools import score_grasp_recording as scorer
    saved['pairs'][0]['palm']['axis_deg'] = 179
    saved['pairs'][0]['palm'].pop('axis_points_px')
    from unittest.mock import patch
    detector = scorer.detect

    def detect_at_one_degree(frame, colour):
        candidates = detector(frame, colour)
        for candidate in candidates:
            candidate['shape']['axis_deg'] = 1
        return candidates

    with patch.object(scorer, 'detect', detect_at_one_degree):
        metric = scorer.score(recording, saved)['metrics']['palm']['errors']['axis_deg']
    assert metric == dict(labelled=1, measured=1, mean=2, maximum=2)


def test_fixed_pose_fit_uses_independent_points_and_millimetres():
    from tools.score_grasp_recording import fixed_pose_fit
    config = dict(frame='fixture_origin', pose='clamped', role='elbow', tolerance_mm=.5)
    local = [[0,0,0], [20,0,0], [0,30,0], [4,8,6]]
    rows = [dict(frame=i, set='fit' if i<3 else 'check', local=p,
                 reference=[100-p[1], 20+p[0], 10+p[2]]) for i,p in enumerate(local)]
    fit = fixed_pose_fit(config, rows)
    assert fit['passed'] and np.allclose(fit['translation_mm'], [100,20,10])
    assert np.allclose(fit['rotation'], [[0,-1,0], [1,0,0], [0,0,1]])
    rows[-1]['reference'][2] += 2
    assert not fixed_pose_fit(config, rows)['passed']
    rows[-1]['reference'] = rows[0]['reference']
    with pytest.raises(ValueError, match='独立'):
        fixed_pose_fit(config, rows)
    rows[-1]['reference'] = [1, 2, 3]
    rows[2]['reference'] = [100, 60, 10]
    with pytest.raises(ValueError, match='手肘原录像第 0、1、2 帧的实体实测拟合点共线'):
        fixed_pose_fit(config, rows)


def test_fixed_review_edits_original_frame_and_keeps_legacy_labels(tmp_path):
    from object_grasp.recording import FrameRecording
    from object_grasp.recording_review import RecordingReview

    recording = tmp_path / 'TEST_ONLY'
    session = dict(window_ms=100, roles={})
    for role in ('palm', 'elbow'):
        session['roles'][role] = dict(source='video', detector='hsv')
        rec = FrameRecording(recording / role, 'video', 20.)
        for i in range(2):
            rec.write(np.zeros((60, 80, 3), np.uint8), i * .1, 'TEST_ONLY', i, 1)
        rec.close('TEST_ONLY')
    (recording / 'session.json').write_text(json.dumps(session), encoding='utf-8')
    labels = dict(recording='TEST_ONLY', pairs=[
        dict(palm=dict(frame=0, target_px=[1, 2], fingertips_px=dict(index=None), axis_deg=0),
             elbow=dict(frame=0)),
        dict(palm=dict(frame=0), elbow=dict(frame=1)),
    ])
    legacy = tmp_path / 'legacy_TEST_ONLY.json'
    legacy.write_text(json.dumps(labels), encoding='utf-8')
    service = RecordingReview(tmp_path / 'reviews')
    state = service.dispatch('import', dict(path=str(legacy)))['review']
    config = dict(frame='TEST_ONLY fixture', pose='fixed', role='palm', tolerance_mm=1)
    identifier = state['id']
    service.dispatch('fixed_frame', dict(id=identifier, config=config))
    point = dict(id=identifier, index=0, role='palm', frame=0)
    with pytest.raises(ValueError, match='真值坐标'):
        service.dispatch('fixed_reference', dict(**point, reference=dict(set='fit', point_mm=[1, None, 0])))
    ref = dict(set='fit', point_mm=[1, 2, 0])
    service.dispatch('fixed_reference', dict(**point, reference=ref))
    service.dispatch('position', dict(id=identifier, index=1, role='palm'))
    with pytest.raises(ValueError, match='当前画面'):
        service.dispatch('fixed_reference', dict(**point, reference=None))
    service = RecordingReview(service.folder)
    state = service.dispatch('resume', {})['review']
    assert state['index'] == 1 and state['fixed_frame'] == config
    assert state['frames']['palm']['fixed_reference'] == ref
    assert 'fixed_reference' not in state['frames']['elbow']
    with pytest.raises(ValueError, match='手心原录像第 0 帧'):
        service.dispatch('fixed_frame', dict(id=identifier, config={**config, 'role': 'elbow'}))
    with pytest.raises(ValueError, match='手心原录像第 0 帧.*几何绑定'):
        service.dispatch('score', dict(id=identifier))
    service.dispatch('fixed_reference', dict(**{**point, 'index': 1}, reference=None))
    service.dispatch('fixed_frame', dict(id=identifier, config=None))
    assert service.dispatch('score', dict(id=identifier))['result']['fixed_frame'] is None
    assert json.loads(Path(state['labels_path']).read_text(encoding='utf-8'))['pairs'] == labels['pairs']
    assert json.loads(legacy.read_text(encoding='utf-8')) == labels


def test_reviewed_profile_role_size_and_marker_geometry(tmp_path):
    ident='20261128_123456_aabbccdd'
    folder=tmp_path/ident
    captures=folder/'validation'/'1'
    captures.mkdir(parents=True)
    result=dict(camera_matrix=[[500,0,250],[0,500,180],[0,0,1]],dist_coeffs=[0.]*5)
    doc=dict(id=ident,revision=1,result=result,image_size=[500,360],role='elbow',camera_id=1,camera_label='B')
    (folder/'session.json').write_text(json.dumps(doc),'utf8')
    parent=SimpleNamespace(lock=threading.RLock(),doc=doc,folder=folder,count=lambda:15,_editable=lambda:None)
    opts=dict(confirmed=True,tolerance_mm=1)
    with pytest.raises(ValueError, match='尺测'):
        approve(parent,opts)
    (captures/'m.json').write_text(json.dumps(dict(confirmed=True, fit_key=fit_key(doc),absolute_error_mm=.5)),'utf8')
    approve(parent,opts)
    binding=dict(session=ident,confirmed=True,label='B',marker_ids=[1,2],marker_mm=30)
    with pytest.raises(ValueError):
        RoleGeometry(tmp_path,'palm',1,binding)
    g=RoleGeometry(tmp_path,'elbow',1,binding)
    # A recording pins the reviewed parameters used by this stream.
    from object_grasp.dual import DualSession
    dual = DualSession(lambda: SimpleNamespace(role_geometry=None), tmp_path / 'dual')
    dual.streams['elbow'].role_geometry = g
    dual.options = {'elbow': dict(source='camera', camera=1, binding=binding)}
    saved = dual.recording_options()['elbow']['binding']
    assert 'recorded_profile' not in binding
    frame=np.full((360,500,3),255,np.uint8)
    dictionary=cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    for x, num in [(80,1),(280,2)]:
        marker=cv2.aruco.generateImageMarker(dictionary,num,100)
        frame[120:220,x:x+100]=cv2.cvtColor(marker,cv2.COLOR_GRAY2BGR)
    measured=g.measure(frame,[250,180])
    moved = RoleGeometry(tmp_path/'absent', 'elbow', 1, saved, replay=True)
    assert np.allclose(moved.measure(frame,[250,180])['object_in_palm_mm'], measured['object_in_palm_mm'])
    with pytest.raises(FileNotFoundError):
        RoleGeometry(tmp_path/'absent', 'elbow', 1, saved)
    with pytest.raises(ValueError):
        RoleGeometry(tmp_path, 'elbow', 1, dict(saved, recorded_profile={}), replay=True)
    assert measured['ray_xy']==[0,0]
    assert np.linalg.norm(measured['object_in_palm_mm'])==pytest.approx(60.6,abs=2)
    with pytest.raises(ValueError,match='分辨率'):
        g.measure(frame[:300])
    frame[:,270:]=255
    assert g.measure(frame)['object_in_palm_mm'] is None
    doc['revision']+=1
    (folder/'session.json').write_text(json.dumps(doc),'utf8')
    with pytest.raises(ValueError):
        RoleGeometry(tmp_path,'elbow',1,binding)

def test_physical_confirmation_expires_on_target_change(bench):
    frame = feed(bench)
    bench.action('hand_connect', {'port':'TEST'})
    bench.action('hand_capture', {'name':'pose'})
    review = bench.action('physical_preview', {'name':'pose'})['plan']
    bench._ingest(np.zeros_like(frame), time.monotonic())
    feed(bench)
    with pytest.raises(ValueError):
        bench.action('physical_start', dict(template='pose', confirmed=True, reviewed=review,
                    object_id='cup', condition='desk', criterion='held', policy='fixed'))
    assert not bench.hand_bench.hand.sent and bench.trials.current is None

@pytest.mark.parametrize('role', ['primary', 'support'])
def test_replay_cannot_drive_a_physical_trial(bench, monkeypatch, role):
    feed(bench)
    bench.action('hand_connect', {'port':'TEST'})
    bench.action('hand_capture', {'name':'pose'})
    obs = bench._agent_observation()
    if role == 'primary':
        obs['source'] = 'video'
    else:
        obs['support_view'] = {'source':'video', 'frame_fresh':True}
    monkeypatch.setattr(bench, '_agent_observation', lambda: obs)
    with pytest.raises(ValueError, match='真实相机'):
        bench.action('physical_start', {'template':'pose', 'confirmed':True})
    assert not bench.hand_bench.hand.sent and bench.trials.current is None


def test_score_ignores_archived_demo(tmp_path):
    from tools.score_grasp_recording import make_labels
    (tmp_path/'session.json').write_text(json.dumps({'roles': {
        'elbow': {'source':'camera'}, 'palm': {'source':'demo'}}}), encoding='utf8')
    with pytest.raises(ValueError, match='来源'):
        make_labels(tmp_path, 2)


def test_saved_camera_reopens_single_role_and_calibrates(bench, monkeypatch):
    bench.action('camera_prefer', {'role': 'elbow'})
    with pytest.raises(ValueError, match='绑定'):
        bench.action('start', {'source': 'camera'})
    bench.action('camera_bind', dict(role='elbow', binding=dict(camera=0, resolution='640x480', fps=30)))
    with pytest.raises(ValueError, match='同一个'):
        bench.action('camera_bind', dict(role='palm', binding=dict(camera=0)))
    bench.action('camera_bind', dict(role='palm', binding=dict(camera=5)))

    reopened = Workbench()
    try:
        assert not reopened.running and reopened.snapshot()['camera_preferences']['role'] == 'elbow'
        monkeypatch.setattr(reopened, '_capture', lambda *args: None)
        reopened.action('start', {'source': 'camera'})
        assert (reopened.camera, reopened.role_label, reopened.requested_resolution, reopened.requested_fps) == (0, 'elbow', '640x480', 30)
        feed(reopened)
        assert reopened.calibration_frame('elbow')[1]['camera'] == 0
        assert reopened._agent_observation()['fresh']
        with pytest.raises(ValueError):
            reopened.calibration_frame('palm')
        reopened.action('camera_prefer', {'role': 'palm'})
        assert not reopened._agent_observation()['fresh']
        with pytest.raises(ValueError, match='不匹配'):
            reopened.action('start', {'source':'camera', 'camera_role':'palm', 'camera':0})
        reopened.action('start', {'source':'camera'})
        assert reopened.camera == 5 and reopened.role_label == 'palm'
        reopened.action('camera_bind', dict(role='palm', binding=None))
        with pytest.raises(ValueError, match='绑定'):
            reopened.action('start', {'source':'camera'})
    finally:
        reopened.close()


@pytest.mark.parametrize('primary,other', [('palm','elbow'), ('elbow','palm')])
def test_selected_dual_primary_and_trial_recordings(bench, primary, other):
    bench.action('camera_prefer', {'role':primary})
    bench.dual.options = {r:dict(source='camera',camera=i) for i,r in enumerate(('palm','elbow'))}
    for role, settings in bench.dual.options.items():
        bench.action('camera_bind', dict(role=role,binding=settings))
        stream = bench.dual.streams[role]
        stream.camera = settings['camera']
        stream.colour = 'red'
        feed(stream)
    bench.action('hand_connect', {'port':'TEST'})
    bench.action('hand_capture', {'name':'pose'})
    obs = bench._agent_observation()
    assert obs['fresh'] and obs['role'] == primary and obs['support_view']['role'] == other
    review = bench.action('physical_preview', {'name':'pose'})['plan']['observation']
    assert review['role'] == primary and review['camera'] == bench.dual.options[primary]['camera']
    trial = bench.action('trial_start', dict(object_id='cup',condition='desk',criterion='held',
                         template='pose',policy='fixed'))['trial']
    events = {e['kind']:e['data'] for e in trial['events']}
    assert set(events['recordings']) == {'palm','elbow'}
    assert events['capture_settings']['primary_role'] == primary
    with pytest.raises(ValueError, match='先结束'):
        bench.action('camera_prefer', {'role':other})
    bench.dual.streams[other].halt()
    assert not bench._agent_observation()['fresh']


def test_debug_connection_and_partial_torque_readback(bench, monkeypatch):
    hand = bench.hand_bench
    bench.action('hand_connect', {'port':'TEST_ONLY'})
    old = hand.snapshot()['connection']
    bench.action('hand_disconnect', {})
    bench.action('hand_connect', {'port':'TEST_ONLY'})
    with pytest.raises(ValueError, match='连接已改变'):
        bench.action('hand_debug_move', dict(connection=old, name='index', value=20, speed=15))
    assert not hand.hand.sent
    confirmed = {name:(name != 'middle', 'TEST_ONLY') for name in CHANNELS}
    monkeypatch.setattr(hand.hand, 'emergency_stop', lambda: dict(confirmed))
    with pytest.raises(ValueError, match='中指'):
        bench.action('hand_estop', {})
    assert hand.snapshot()['stopped']
    assert [n for n, ok in hand.snapshot()['torque_off_confirmed'].items() if not ok] == ['middle']
    confirmed['middle'] = (True, 'TEST_ONLY')
    bench.action('hand_estop', {})
    assert all(hand.snapshot()['torque_off_confirmed'].values()) and not bench.hand_fault


def test_changed_recording_requires_new_grasp_preview(bench, tmp_path):
    feed(bench)
    bench.action('hand_connect', {'port':'TEST_ONLY'})
    bench.action('hand_capture', {'name':'pose'})
    plan = bench.action('physical_preview', {'name':'pose'})['plan']
    assert plan['recording'] == {'mode':'dedicated', 'existing':{'single':None}}
    bench.start_recording(tmp_path / 'existing')
    with pytest.raises(ValueError, match='重新预览'):
        bench.action('physical_start', dict(template='pose', confirmed=True, reviewed=plan))
    assert bench.recorder.active and not bench.trials.current and not bench.hand_bench.hand.sent


def test_hand_debug_move_requires_connection_and_gates(bench):
    b = bench.hand_bench
    with pytest.raises(ValueError, match='连接'):
        bench.action('hand_debug_move', {'name':'index', 'mode':'offset', 'value':100, 'speed':30})
    bench.action('hand_connect', {'port':'FAKE'})
    bench.action('hand_estop', {})
    with pytest.raises(ValueError, match='力矩'):
        bench.action('hand_debug_move', {'name':'index', 'mode':'offset', 'value':100, 'speed':30})
    bench.action('hand_disconnect', {})
    bench.action('hand_connect', {'port':'FAKE'})
    b.pending = {'name':'demo'}
    with pytest.raises(ValueError, match='回读'):
        bench.action('hand_debug_move', {'name':'index', 'mode':'offset', 'value':100, 'speed':30})
    b.pending = None
    assert not b.hand.sent


def test_hand_debug_move_offset_absolute_and_limits(bench):
    b = bench.hand_bench
    bench.action('hand_connect', {'port':'FAKE'})
    bench.action('hand_debug_move', {'name':'index', 'mode':'offset', 'value':500, 'speed':45})
    assert b.hand.sent[-1] == {'index':600}   # base 100 + offset 500
    bench.action('hand_debug_move', {'name':'index', 'mode':'absolute', 'value':1234, 'speed':45})
    assert b.hand.sent[-1] == {'index':1234}
    with pytest.raises(ValueError, match='±20000'):
        bench.action('hand_debug_move', {'name':'index', 'mode':'absolute', 'value':90000, 'speed':45})
    with pytest.raises(ValueError, match='速度'):
        bench.action('hand_debug_move', {'name':'index', 'mode':'offset', 'value':10, 'speed':61})
    with pytest.raises(ValueError, match='无效通道'):
        bench.action('hand_debug_move', {'name':'pinky', 'mode':'offset', 'value':10, 'speed':45})
    snapshot = b.snapshot()
    assert snapshot['feedback']['index'] == 1234 - b.hand.base['index']
    assert snapshot['channels'][0]['label'] and snapshot['bases']['index'] == 100


def test_hand_base_actions_clear_captured_poses(bench):
    b = bench.hand_bench
    bench.action('hand_connect', {'port':'FAKE'})
    b.poses['demo'] = {'index':20}
    b.pose_limits['demo'] = {}
    reply = bench.action('hand_base_set', {'name':'index', 'value':150})
    assert b.hand.base['index'] == 150 and not b.poses
    assert '150' in reply['message'] and '失效' in reply['message']
    b.poses['demo2'] = {'index':20}; b.pose_limits['demo2'] = {}
    bench.action('hand_base_here', {'name':'index'})
    assert b.hand.base['index'] == b.hand.values['index'] and not b.poses
    bench.action('hand_base_restore', {'name':'index'})
    assert b.hand.base['index'] == b.hand.startup_base['index']


def test_hand_rebase_whole_hand_and_snapshots(bench):
    b = bench.hand_bench
    bench.action('hand_connect', {'port':'FAKE'})
    b.hand.values.update({n: 222 for n in CHANNELS})
    reply = bench.action('hand_rebase', {})
    assert b.hand.base == {n: 222 for n in CHANNELS}
    assert '漂移' in reply['message']
    bench.action('hand_snapshot_save', {'kind':'manual'})
    bench.action('hand_snapshot_save', {'kind':'auto'})
    b.hand.values.update({n: 333 for n in CHANNELS})
    bench.action('hand_snapshot_save', {'kind':'auto'})
    assert len(b.hand.base_history['manual']) == 1
    assert len(b.hand.base_history['auto']) == 2      # rolling limit keeps newest 2
    bench.action('hand_rebase', {})
    b.poses['demo'] = {'index': 0}
    selected = {'kind':'manual', 'snapshot_id': b.snapshot()['base_history']['manual'][0]['id']}
    reply = bench.action('hand_snapshot_restore', selected)
    assert b.hand.base == {n: 222 for n in CHANNELS} and not b.poses and '失效' in reply['message']
    with pytest.raises(ValueError, match='重新选择'):
        bench.action('hand_snapshot_restore', {'kind':'manual', 'snapshot_id':'missing'})
    bench.action('hand_snapshot_delete', selected)
    assert not b.hand.base_history['manual']
    with pytest.raises(ValueError, match='类型'):
        bench.action('hand_snapshot_save', {'kind':'bad'})


def test_hand_debug_reset_returns_far_out_servo_to_base(bench):
    b = bench.hand_bench
    bench.action('hand_connect', {'port':'FAKE'})
    b.hand.values['index'] = b.hand.base['index'] + 14334   # parked beyond envelope
    bench.action('hand_debug_reset', {'name':'index', 'connection': b.connection_id})
    assert b.hand.values['index'] == b.hand.base['index']
    assert b.hand.sent[-1] == {'index': 0}
    bench.action('hand_estop', {})
    with pytest.raises(ValueError, match='力矩'):
        bench.action('hand_debug_reset', {'name':'index', 'connection': b.connection_id})


def test_reset_rejects_missing_or_superseded_connection(bench):
    bench.action('hand_connect', {'port': 'FAKE_A'})
    old = bench.hand_bench.connection_id
    bench.action('hand_disconnect', {})
    bench.action('hand_connect', {'port': 'FAKE_B'})
    for args in ({}, {'connection': old}):
        with pytest.raises(ValueError, match='连接'):
            bench.action('hand_debug_reset', {'name': 'index', **args})
    assert not bench.hand_bench.hand.sent


@pytest.mark.parametrize('change', ['estop', 'reconnect', 'target', 'base'])
def test_rule_preview_drops_recommendation_if_setup_changes(bench, monkeypatch, change):
    bench.action('hand_connect', {'port': 'FAKE_A'})
    observed = {'fresh': True, 'instance': 'first', 'target_id': 'cup'}
    monkeypatch.setattr(bench, '_agent_observation', lambda: dict(observed))

    def recommend(args, obs, poses, bases):
        if change == 'estop':
            bench.action('hand_estop', {})
        elif change == 'reconnect':
            bench.action('hand_disconnect', {})
            bench.action('hand_connect', {'port': 'FAKE_B'})
        elif change == 'base':
            bench.action('hand_base_set', {'name': 'index', 'value': 200})
        else:
            observed['instance'] = 'second'
        return {'template': 'cup'}

    monkeypatch.setattr(bench.trials, 'recommend', recommend)
    with pytest.raises(ValueError, match='重新观察'):
        bench.action('trial_recommend', {})
    assert not bench.hand_bench.hand.sent


@pytest.mark.parametrize('action', ['trial_recommend', 'trial_start', 'physical_start',
                                    'physical_preview', 'trial_register_rule_decision'])
def test_rule_history_lookup_never_delays_torque_off(bench, action, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    entered, release = threading.Event(), threading.Event()
    def blocked_rows(*args):
        entered.set()
        assert release.wait(4)
        return []

    bench.action('hand_connect', {'port': 'FAKE'})
    monkeypatch.setattr(bench.trials, '_record_files', blocked_rows)
    inputs = dict(object_id='cup', criterion='hold', condition='desk', policy='rule')
    if action != 'trial_recommend':
        inputs['trial_mode'] = 'holdout'
    with ThreadPoolExecutor(2) as pool:
        query = pool.submit(bench.action, action, inputs)
        try:
            assert entered.wait(2)
            stop = pool.submit(bench.action, 'hand_estop', {})
            assert stop.result(timeout=1)['torque_off']
            assert bench.hand_bench.hand.stops == 1
        finally:
            release.set()
        with pytest.raises(ValueError):
            query.result(timeout=2)  # deliberately no live target or prior decision
    assert not bench.hand_bench.hand.sent


def test_hand_debug_blocked_during_running_trial(bench):
    feed(bench)
    bench.action('hand_connect', {'port':'FAKE'})
    bench.action('hand_capture', {'name':'measured'})
    args = dict(object_id='cup', condition='desk', criterion='held', template='measured', policy='fixed', material='paper')
    plan = bench.action('physical_preview', {'name':'measured'})['plan']
    bench.action('physical_start', dict(args, confirmed=True, reviewed=plan))
    assert bench.trials.current
    sent_before = len(bench.hand_bench.hand.sent)
    with pytest.raises(ValueError, match='试验'):
        bench.action('hand_debug_move', {'name':'index', 'mode':'offset', 'value':10, 'speed':30})
    with pytest.raises(ValueError, match='试验'):
        bench.action('hand_base_set', {'name':'index', 'value':120})
    assert len(bench.hand_bench.hand.sent) == sent_before


@pytest.mark.parametrize("action", ["trial_report", "trial_policy_comparison"])
def test_history_report_does_not_delay_estop(bench, monkeypatch, action):
    from concurrent.futures import ThreadPoolExecutor
    entered, release = threading.Event(), threading.Event()

    def slow_records(**kwargs):
        entered.set()
        assert release.wait(4)
        return []

    bench.action("hand_connect", {"port": "FAKE"})
    monkeypatch.setattr(bench.trials, "records", slow_records)
    with ThreadPoolExecutor(2) as pool:
        report = pool.submit(bench.action, action, {})
        try:
            assert entered.wait(2)
            stop = pool.submit(bench.action, "hand_estop", {})
            assert stop.result(timeout=1)["torque_off"]
            assert bench.hand_bench.hand.stops == 1
        finally:
            release.set()
        report.result(timeout=2)


@pytest.mark.parametrize("action", ["hand_base_set", "hand_base_here", "hand_base_restore",
                                    "hand_rebase", "hand_snapshot_restore"])
def test_changed_base_invalidates_pose_even_if_readback_fails(bench, monkeypatch, action):
    bench.action("hand_connect", {"port": "FAKE"})
    bench.action("hand_snapshot_save", {"kind": "auto"})
    bench.action("hand_base_set", {"name": "index", "value": 105})
    bench.action("hand_capture", {"name": "A"})
    hand = bench.hand_bench
    args = {"name": "index", "value": 107, "kind": "auto",
            "snapshot_id": hand.hand.base_history["auto"][0].get("id")}
    with monkeypatch.context() as fault:
        def fail_read():
            raise RuntimeError("simulated read failure")
        fault.setattr(hand.hand, "read_offsets", fail_read)
        with pytest.raises(ValueError, match="基准已.*回读失败"):
            bench.action(action, args)
    assert hand.hand.base["index"] != 105
    assert not (hand.poses or hand.pose_limits or hand.pose_sources or hand.last_feedback)
    with pytest.raises(ValueError):
        bench.action("hand_play", {"name": "A", "confirmed": True})
    assert not hand.hand.sent


@pytest.mark.parametrize("action", ["hand_snapshot_restore", "hand_snapshot_delete"])
def test_rolled_snapshot_cannot_select_another_baseline(bench, action):
    bench.action("hand_connect", {"port": "FAKE"})
    for value in (100, 200, 300):
        bench.action("hand_base_set", {"name": "index", "value": value})
        result = bench.action("hand_snapshot_save", {"kind": "auto"})
        if value == 100:
            selected = result["hand"]["base_history"]["auto"][0]["id"]
    hand = bench.hand_bench.hand
    with pytest.raises(ValueError, match="重新选择"):
        bench.action(action, {"kind": "auto", "index": 0, "snapshot_id": selected})
    with pytest.raises(ValueError, match="重新选择"):
        bench.action(action, {"kind": "auto", "index": 0})
    assert [s["positions"]["index"] for s in hand.base_history["auto"]] == [200, 300]
    assert hand.base["index"] == 300
