"""Exercise the workbench's camera UI and optional recording round trip with TEST_ONLY devices."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from types import SimpleNamespace
from zipfile import ZipFile

import cv2
import numpy as np
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from object_grasp import app, camera_probe
from tools.score_grasp_recording import recording_setup


def save_binding(page, role, index):
    page.locator('#preferredCamera').select_option(role)
    page.wait_for_function('role => state.camera_preferences.role === role', arg=role)
    page.locator('#preferredCameraBind').click()
    page.locator(f'#{role}Camera').fill(str(index))
    page.locator('#cameraApply').click()
    expect(page.locator('#cameraDialog')).to_be_hidden()


def check(page, devices):
    def start():
        page.locator('#dualStart').click()
        page.wait_for_function('state.dual.streams.palm.frame_fresh')

    def stop():
        page.locator('#dualStop').click()
        page.wait_for_function('!state.dual.active')

    def open_roles():
        page.locator('[data-page="dual"]').click()
        start()
        page.wait_for_function('state.dual.pair.both_fresh')

    def scan(count, previous=None):
        page.locator('#cameraSettingsGlobal').click()
        page.locator('#cameraMax').fill('1')
        with page.expect_response(lambda response: response.url.endswith('/api/do')
                                  and response.request.post_data_json.get('action') == 'cameras_scan') as started:
            page.locator('#cameraScan').click()
        assert started.value.ok
        if previous is not None:
            page.wait_for_function('''prior => {
                const previews = Array.from(document.querySelectorAll('#cameraDevices img'), item => item.src);
                return previews.length === prior.length && previews.some((preview, i) => preview !== prior[i]);
            }''', arg=previous)
        expect(page.locator('#cameraScanState')).to_contain_text(f'检测结束：已检查 2/2，发现 {count} 台')
        previews = page.locator('#cameraDevices img').evaluate_all('items => items.map(item => item.src)')
        page.locator('#cameraDialogClose').click()
        assert len(previews) == count
        return previews

    def colour(role):
        encoded = page.locator(f'#{role}Image').get_attribute('src')
        return page.evaluate("""async url => {
            const image = new Image();
            image.src = url;
            await image.decode();
            const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d');
            ctx.drawImage(image, 0, 0);
            return [...ctx.getImageData(20, 10, 1, 1).data].slice(0, 3)
              .reduce((best, value, i, values) => value > values[best] ? i : best, 0);
        }""", encoded)

    save_binding(page, 'palm', 0)
    save_binding(page, 'elbow', 1)
    page.reload()
    page.wait_for_function('state?.camera_preferences.bindings.elbow?.camera === 1')
    original_previews = scan(2)
    assert original_previews[0] != original_previews[1]
    open_roles()
    assert (colour('palm'), colour('elbow')) == (1, 0)
    expect(page.locator('#palmStatus')).to_contain_text('角色待核对')
    page.locator('#palmCheckCameraRole').click()
    expect(page.locator('#palmStatus')).to_contain_text('本次画面角色已人工核对')
    expect(page.locator('#elbowStatus')).to_contain_text('角色待核对')
    stop()

    devices[0], devices[1] = devices[1], devices[0]
    assert scan(2, original_previews) == original_previews[::-1]
    open_roles()
    assert (colour('palm'), colour('elbow')) == (0, 1)
    swapped = page.locator('#palmStatus').inner_text()
    print('TEST_ONLY swapped index contents:', swapped)
    assert '角色待核对' in swapped
    stop()

    page.locator('[data-page="agent"]').click()
    page.locator('#preferredCamera').select_option('palm')
    page.wait_for_function("state.camera_preferences.role === 'palm'")
    page.locator('#preferredCameraBind').click()
    page.locator('#cameraUnbind').click()
    expect(page.locator('#cameraDialog')).to_be_hidden()
    save_binding(page, 'elbow', 0)
    save_binding(page, 'palm', 1)
    open_roles()
    assert (colour('palm'), colour('elbow')) == (1, 0)
    print('TEST_ONLY corrected mapping after rebind: palm=1, elbow=0')
    stop()

    missing = devices.pop(0)
    assert scan(1) == original_previews[:1]
    start()
    expect(page.locator('#elbowEmpty')).to_contain_text('无法打开相机')
    expect(page.locator('#elbowImage')).to_be_hidden()
    expect(page.locator('#elbowCheckCameraRole')).to_be_hidden()
    assert colour('palm') == 1
    assert not page.evaluate('state.dual.pair.both_fresh')
    print('TEST_ONLY missing:', page.locator('#elbowStatus').inner_text())
    stop()
    page.reload()
    page.wait_for_function('state?.camera_preferences.bindings.elbow?.camera === 0')
    devices[0] = missing
    open_roles()
    assert (colour('palm'), colour('elbow')) == (1, 0)
    stop()

    devices[0] = devices[1] = 1
    previews = scan(2)
    assert previews[0] == previews[1]
    start()
    page.wait_for_function('state.dual.pair.both_fresh')
    ambiguous = page.locator('#elbowStatus').inner_text()
    print('TEST_ONLY identical previews:', ambiguous)
    assert '角色待核对' in ambiguous
    expect(page.locator('#palmStatus')).to_contain_text('角色待核对')
    stop()

    page.locator('[data-page="agent"]').click()
    expect(page.locator('#preferredCameraStatus')).to_contain_text('已保存编号，打开后核对角色')
    page.locator('#preferredCameraOpen').click()
    expect(page.locator('#singleCameraRoleStatus')).to_contain_text('角色待核对')
    page.locator('#singleCheckCameraRole').click()
    expect(page.locator('#singleCameraRoleStatus')).to_contain_text('本次画面角色已人工核对')
    page.route('**/api/state', lambda route: route.abort())
    expect(page.locator('#singleCameraRoleStatus')).to_contain_text('角色待核对')
    expect(page.locator('#singleCheckCameraRole')).to_be_hidden()
    page.unroute('**/api/state')
    page.locator('#stopSource').click()
    expect(page.locator('#singleCheckCameraRole')).to_be_hidden()


TRIAL_RESULT = dict(state='failure', dropped=True, notes='TEST_ONLY operator observed a drop')


def check_debug_controls(page, bench):
    hand = bench.hand_bench
    confirmed = {c['name']: (c['name'] != 'middle', 'TEST_ONLY') for c in hand.snapshot()['channels']}
    hand.hand = SimpleNamespace(connected=True, base={}, disconnect=lambda: None,
                                emergency_stop=lambda: dict(confirmed))
    hand.connection_id = 'TEST_ONLY debug'
    page.locator('[data-page="debugCenter"]').click()
    page.locator('#handDebugEnter').click()
    expect(page.locator('#handDebugStatus')).to_contain_text('基准调试可用')
    expect(page.locator('#handEstop')).to_be_in_viewport()
    page.locator('#handDebugLive').check()
    moves = []

    def intercept(route):
        if route.request.post_data_json.get('action') == 'hand_debug_move':
            moves.append(route)
            page.evaluate('window.testMoveIntercepted = true')
        else:
            route.continue_()

    # Hold a real browser request so another slider input gets queued behind it.
    page.route('**/api/do', intercept)
    slider = page.locator('#handDebugSlider')
    drag = "(s, v) => {s.value=v; s.dispatchEvent(new Event('input', {bubbles:true}));}"
    page.evaluate("""() => {
        const slider = document.querySelector('#handDebugSlider');
        slider.value=10; slider.dispatchEvent(new Event('input', {bubbles:true}));
        document.querySelector('[data-channel="middle"] button').click();
    }""")
    page.wait_for_timeout(200)
    assert not moves, 'switching channels must cancel the unsent timer'
    with page.expect_event('request', predicate=lambda req: req.method == 'POST' and
                           req.post_data_json.get('action') == 'hand_debug_move'):
        slider.evaluate(drag, '12')
    page.wait_for_function('window.testMoveIntercepted === true')
    assert len(moves) == 1 and moves[0].request.post_data_json['name'] == 'middle'
    slider.evaluate(drag, '13')
    page.locator('[data-channel="index"] button').click()
    moves[0].fulfill(json={'ok': True})
    page.wait_for_timeout(250)
    assert len(moves) == 1, 'switching channels must cancel the queued drag'
    page.unroute('**/api/do', intercept)
    page.locator('#handEstop').click()
    expect(page.locator('#handDebugStatus')).to_contain_text('关力矩未确认：中指')
    assert not page.locator('#handDebugLive').is_checked()
    page.locator('[data-page="agent"]').click()
    expect(page.locator('#handStatus')).to_contain_text('关力矩未确认：中指')
    confirmed['middle'] = (True, 'TEST_ONLY')
    page.locator('#handEstop').click()
    expect(page.locator('#handStatus')).to_contain_text('六路关力矩均已回读确认')
    hand.disconnect()


def record_and_export(page, bench, folder, dialog_path=None):
    def start():
        page.locator('[data-page="dual"]').click()
        page.locator('#dualStart').click()
        page.wait_for_function('state.dual.pair.both_fresh')
        expect(page.locator('#palmStatus')).to_contain_text('角色待核对')
        expect(page.locator('#elbowStatus')).to_contain_text('角色待核对')

    def frames_written():
        page.wait_for_function('["palm", "elbow"].every(role => state.dual.streams[role].recording?.frames >= 5)')

    def trial_start(checked_roles):
        page.wait_for_function('state.dual.streams.elbow.stable_seconds >= .5 && state.dual.pair.within_window')
        page.locator('[data-page="agent"]').click()
        for control, value in {'trialObject': 'TEST_ONLY object', 'trialCondition': 'TEST_ONLY desk',
                               'trialCriterion': 'TEST_ONLY held', 'handPose': 'TEST_ONLY pose'}.items():
            page.locator(f'#{control}').fill(value)
        with page.expect_response(lambda response: response.url.endswith('/api/do')
                                  and response.request.post_data_json.get('action') == 'physical_start') as started:
            page.locator('#trialStart').click()
        response = started.value
        assert set(response.request.post_data_json.get('camera_role_epochs', {})) == set(checked_roles)
        body = response.json()
        assert body['ok'], body
        expect(page.locator('#trialId')).to_have_value(body['trial']['id'])
        expect(page.locator('#trialOutcome')).to_have_value('unknown')
        expect(page.locator('#trialRetries')).to_have_value('0')
        expect(page.locator('#trialNotes')).to_have_value('')
        return body['trial']['id']

    def finish(ident, result):
        page.locator('#trialOutcome').select_option(result['state'])
        page.locator('#trialDropped').select_option(json.dumps(result['dropped']) if result['dropped'] is not None else '')
        page.locator('#trialNotes').fill(result['notes'])
        with page.expect_response(lambda response: response.url.endswith('/api/do')
                                  and response.request.post_data_json.get('action') == 'trial_finish') as finished:
            page.locator('#trialFinish').click()
        body = finished.value.json()
        assert body['ok'], body
        trial = body['trial']
        assert trial['id'] == ident and trial['test_only'] is True
        assert {key: trial[key] for key in result} == result
        return trial

    def export(trial, name):
        ident = trial['id']
        path = folder / f'TEST_ONLY_{name}.zip'

        def save(_source, trial_id, bundle):
            assert trial_id == ident and bundle
            snapshot = bench.action('trial_record', {'id': ident})
            assert snapshot['trial']['test_only'] is True
            return {'ok': True, 'path': str(app.export_trial_bundle(snapshot, path, bench.trials.root))}

        if dialog_path is None:
            page.expose_binding(f'export_{name}', save)
            page.evaluate(f'window.pywebview = {{api: {{save_trial_export: window.export_{name}}}}}')
        else:
            dialog_path.write_text(str(path), encoding='utf-8')
        page.locator('[data-page="records"]').click()
        page.locator('#trialExportId').fill(ident)
        page.locator('#trialExportBundle').click()
        expect(page.locator('#trialExportStatus')).to_contain_text(path.name)
        extracted = folder / f'TEST_ONLY_{name}'
        with ZipFile(path) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            assert manifest['trial_id'] == ident and manifest['test_only'] is True
            assert not manifest['missing'] and len(manifest['included']) == 6
            assert json.loads(archive.read('original_trial.json')) == trial
            archive.extractall(extracted)
        portable = extracted / 'trial.json'
        doc = json.loads(portable.read_bytes())
        assert doc['id'] == ident and doc['test_only'] is True
        assert {key: doc[key] for key in TRIAL_RESULT} == {key: trial[key] for key in TRIAL_RESULT}
        assert next(e['data'] for e in doc['events'] if e['kind'] == 'recordings') == {'palm': 'palm', 'elbow': 'elbow'}
        print('TEST_ONLY exported', ident, {key: trial[key] for key in TRIAL_RESULT}, portable, flush=True)
        return portable

    page.locator('[data-page="agent"]').click()
    for i, role in enumerate(('palm', 'elbow')):
        save_binding(page, role, i)
    page.reload()
    page.wait_for_function('state?.camera_preferences.bindings.elbow?.camera === 1')
    page.on('dialog', lambda dialog: dialog.accept())

    start()
    page.locator('#palmCheckCameraRole').click()
    page.locator('#dualRecord').click()
    frames_written()
    session = Path(page.locator('#dualRecordPath').inner_text()) / 'session.json'
    page.locator('#elbowCheckCameraRole').click()
    ident = trial_start(('palm', 'elbow'))
    frames_written()
    page.locator('#trialRetries').fill('1')
    first_trial = finish(ident, TRIAL_RESULT)
    assert first_trial['operator_reported_retries'] == 1
    assert all((session.parent / r / 'frames.avi').is_file() for r in ('palm', 'elbow'))
    page.wait_for_function('!state.dual.recording')
    first = export(first_trial, 'first')

    page.locator('[data-page="dual"]').click()
    page.locator('#palmStop').click()
    page.wait_for_function('!state.dual.streams.palm.running')
    start()
    ident = trial_start(())
    frames_written()
    second_trial = finish(ident, dict(state='unknown', dropped=None, notes=''))
    second = export(second_trial, 'second')
    return first, second, session


def review_recordings(page, first, second, session, dialog_path=None):
    legacy = first.parent.with_name('TEST_ONLY_legacy')
    shutil.copytree(first.parent, legacy)
    for role in ('palm', 'elbow'):
        metadata = legacy / role / 'recording.json'
        doc = json.loads(metadata.read_text(encoding='utf-8'))
        doc.pop('camera_role_check', None)
        metadata.write_text(json.dumps(doc), encoding='utf-8')

    chosen = first
    if dialog_path is None:
        page.expose_binding('choose_TEST_ONLY', lambda _source, kind: str(chosen))
        page.evaluate('window.pywebview = {api: {choose_recording_review_file: window.choose_TEST_ONLY}}')
    page.locator('[data-page="debugCenter"]').click()
    page.locator('#reviewEnter').click()
    for chosen, expected in (
        (first, ('设备 0 · 已人工核对', '设备 1 · 已人工核对')),
        (second, ('设备 0 · 角色待核对', '设备 1 · 角色待核对')),
        (legacy / 'trial.json', ('无核对记录', '无核对记录')),
        (session, ('设备 0 · 已人工核对', '设备 1 · 角色待核对')),
    ):
        _, paths = recording_setup(chosen.parent)
        assert all(paths[role] == chosen.parent / role for role in ('palm', 'elbow'))
        if dialog_path is not None:
            dialog_path.write_text(str(chosen), encoding='utf-8')
        page.locator('#reviewChoose').click()
        expect(page.locator('#reviewInspectionPath')).to_have_text(str(chosen))
        expect(page.locator('#reviewReadiness')).to_have_text('录像可供标注')
        if chosen.name == 'trial.json':
            doc = json.loads(chosen.read_bytes())
            summary = page.locator('#reviewInspectionTrial')
            expect(summary).to_contain_text(doc['id'], timeout=2500)
            expect(summary).to_contain_text('失败 · 发生掉落' if doc['state'] == 'failure' else '结果未知 · 掉落情况未记录')
            if doc['notes']:
                expect(summary).to_contain_text(doc['notes'])
        else:
            expect(page.locator('#reviewInspectionTrial')).to_be_hidden()
        for role in ('palm', 'elbow'):
            card = page.locator(f'#reviewInspectionRoles [data-role="{role}"]')
            if chosen.name == 'trial.json':
                card.locator('summary').click()
                image = card.locator('img')
                expect(image).to_be_visible()
                expect(image).to_have_js_property('naturalWidth', 100)
                with page.expect_response(lambda response: '/api/recording-review/image?' in response.url
                                          and 'index=1' in response.url) as next_frame:
                    card.locator('input[type=range]').press('ArrowRight')
                assert next_frame.value.ok
                expect(image).to_have_attribute('alt', re.compile('原录像第 1 帧'))
        print('TEST_ONLY', chosen.parent.name, page.locator('#reviewInspectionRoles strong').all_text_contents(), flush=True)
        for role, status in zip(('palm', 'elbow'), expected):
            expect(page.locator(f'#reviewInspectionRoles [data-role="{role}"]')).to_contain_text(status)
        if dialog_path is not None and chosen == first:
            page.screenshot(path=dialog_path.parent / 'reopened_trial_TEST_ONLY.png', full_page=True)


@contextmanager
def serve(folder, browser):
    app.ROOT = folder
    workbench = app.Workbench()
    workbench.trials.test_only = True
    workbench.cameras.probe = lambda index, cancel: camera_probe.probe(index)
    server = app.make_server(workbench)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = browser.new_page()
    page.set_default_timeout(10000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        page.goto(f'http://127.0.0.1:{server.server_port}')
        page.wait_for_function('state?.camera_preferences')
        yield page, workbench
        assert not errors, errors
    finally:
        page.context.close()
        workbench.close()
        server.shutdown()
        server.server_close()


def fake_capture(folder, devices, recording):
    real_capture = cv2.VideoCapture

    class Capture:
        def __init__(self, index):
            assert type(index) is int, 'TEST_ONLY accepts only fake camera indices'
            self.channel = devices.get(index)

        def isOpened(self):
            return self.channel is not None

        def get(self, prop):
            return 20.

        def set(self, prop, value):
            return True

        def read(self):
            time.sleep(.02)
            frame = np.zeros((80, 100, 3), np.uint8)
            if recording:
                frame[15:65, 25:75, self.channel] = 200
            else:
                frame[:, :, self.channel] = 200
            return True, frame

        def release(self):
            pass

    def capture(source):
        if type(source) is int:
            return Capture(source)
        assert Path(source).is_relative_to(folder), source
        return real_capture(source)

    return capture


def fake_trial_hand(workbench):
    workbench.trials.test_only = True
    hand = workbench.hand_bench
    hand.hand = SimpleNamespace(connected=True, base={}, disconnect=lambda: None)
    hand.poses['TEST_ONLY pose'] = {}
    hand.pose_limits['TEST_ONLY pose'] = {}
    hand.pose_sources['TEST_ONLY pose'] = 'TEST_ONLY'
    hand.action = lambda *args: {'plan': {'channels': {}, 'speed': 0}, 'feedback': {}}


def main():
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    folder = ROOT / 'logs/object_grasp' / f'camera_roles_TEST_ONLY_{stamp}_{os.getpid()}'
    folder.mkdir(parents=True)
    os.environ.update(TEMP=str(folder), TMP=str(folder))
    recording = '--recording' in sys.argv[1:]
    devices = {0: 1, 1: 2}
    real_capture = cv2.VideoCapture
    cv2.VideoCapture = fake_capture(folder, devices, recording)
    try:
        with sync_playwright() as api:
            browser = api.chromium.launch(channel='msedge', headless=True)
            try:
                with serve(folder, browser) as (page, workbench):
                    if recording:
                        check_debug_controls(page, workbench)
                        fake_trial_hand(workbench)
                        recordings = record_and_export(page, workbench, folder)
                    else:
                        check(page, devices)
                if recording:
                    with serve(folder / 'reopened', browser) as (page, _):
                        review_recordings(page, *recordings)
            finally:
                browser.close()
    finally:
        cv2.VideoCapture = real_capture


if __name__ == '__main__':
    main()
