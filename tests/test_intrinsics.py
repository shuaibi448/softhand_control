"""Calibration collection regressions using synthetic boards; no real camera."""
import json
import os
import time

import cv2
import numpy as np
import pytest

from object_grasp import charuco_board as cb
from object_grasp.app import Workbench
from object_grasp.intrinsics import Intrinsics, analyze


def board():
    frame = np.full((480, 640, 3), 180, np.uint8)
    for row in range(6):
        for col in range(7):
            frame[90+row*40:90+(row+1)*40, 160+col*40:160+(col+1)*40] = 255*((row+col)%2)
    return frame


class Source:
    def __init__(self):
        self.frame = board()
        self.camera = 4
        self.epoch = 2
        self.stale = False

    def __call__(self, role):
        if self.stale: raise ValueError('No fresh frame')
        return self.frame.copy(), dict(camera=self.camera, epoch=self.epoch, sequence=7,
                                       received_monotonic=time.monotonic(), role=role)


def collection(tmp_path):
    source = Source()
    session = Intrinsics(tmp_path, source)
    session.create(dict(role='single', cols=6, rows=5, square_mm=23.7, camera_label='physical-test-camera'))
    return session, source


@pytest.mark.parametrize('recovers', [True, False])
def test_session_atomic_replace_handles_windows_file_contention(tmp_path, monkeypatch, recovers):
    session, _ = collection(tmp_path)
    target = session.folder / 'session.json'
    original = target.read_bytes()
    replace = os.replace
    attempts = []

    def replace_under_contention(source, destination):
        assert destination == target
        assert target.read_bytes() == original
        attempts.append(source)
        if not recovers or len(attempts) == 1:
            error = PermissionError('TEST_ONLY: temporary Windows file contention')
            error.winerror = 5
            raise error
        replace(source, destination)

    monkeypatch.setattr(os, 'replace', replace_under_contention)
    session.doc['revision'] = 1
    if recovers:
        session._write()
        assert json.loads(target.read_bytes())['revision'] == 1
    else:
        with pytest.raises(PermissionError):
            session._write()
        assert target.read_bytes() == original
        assert list(session.folder.iterdir()) == [target]
    assert len(attempts) > 1
    assert len(set(attempts)) == 1


def test_quality_real_corners_blur_and_duplicate():
    sharp = analyze(board(), 6, 5)
    assert sharp['found'] and len(sharp['corners']) == 30
    assert 0 <= sharp['score'] <= 100
    blurred = analyze(cv2.GaussianBlur(board(), (15, 15), 4), 6, 5)
    assert blurred['found'] and blurred['sharpness'] < sharp['sharpness']
    duplicate = analyze(board(), 6, 5, [sharp['corners']])
    assert duplicate['novelty'] < .025
    assert any('Similar' in w for w in duplicate['warnings'])
    missing = analyze(np.zeros((480, 640, 3), np.uint8), 6, 5)
    assert not missing['found'] and missing['score'] is None


def test_capture_persists_native_pixels_resume_undo_restore(tmp_path):
    session, source = collection(tmp_path)
    session.capture()
    state = session.snapshot(live=True)
    assert state['selected'] == 1 and state['live']['quality']['found']
    assert 'corners' not in state['session']['samples'][0]['quality']
    saved = session.doc['samples'][0]
    decoded = cv2.imdecode(np.frombuffer((session.folder/saved['file']).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    np.testing.assert_array_equal(decoded, source.frame)
    again = Intrinsics(tmp_path, source)
    with pytest.raises(ValueError, match='Confirm'): again.resume(session.doc['id'], False)
    again.resume(session.doc['id'], True)
    again.select()
    assert again.count() == 0 and (again.folder/saved['file']).is_file()
    again.select(1, True)
    assert again.count() == 1
    again.capture()
    assert [s['id'] for s in again.doc['samples']] == [1, 2]
    assert len(list(again.folder.glob('view_*.png'))) == 2
    with pytest.raises(ValueError): again.resume('../other', True)


def test_no_board_and_mismatched_device_or_size_rejected(tmp_path):
    session, source = collection(tmp_path)
    source.frame[:] = 0
    with pytest.raises(ValueError, match='board'): session.capture()
    assert not session.doc['samples']
    source.camera = 5
    with pytest.raises(ValueError, match='changed'): session.capture()
    source.camera = 4
    source.frame = np.zeros((600, 800, 3), np.uint8)
    with pytest.raises(ValueError, match='changed'): session.capture()
    source.stale = True
    assert session.snapshot(live=True)['live'] is None


def test_saving_failure_rolls_back_selection(tmp_path, monkeypatch):
    session, _ = collection(tmp_path)
    session.capture()
    monkeypatch.setattr(session, '_write', lambda: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError): session.select()
    assert session.count() == 1


def synthetic_views(session, count=15):
    doc = session.doc
    obj = np.zeros((30, 3), np.float32)
    obj[:, :2] = np.mgrid[0:6, 0:5].T.reshape(-1, 2)*doc['square_mm']
    matrix = np.array([[780., 0, 320], [0, 790., 240], [0, 0, 1]])
    rng = np.random.default_rng(42)
    for i in range(count):
        r = rng.uniform(-.5, .5, 3)
        t = [rng.uniform(-110, -40), rng.uniform(-100, -20), rng.uniform(420, 740)]
        corners, _ = cv2.projectPoints(obj, r, np.asarray(t), matrix, np.zeros(5))
        doc['samples'].append(dict(id=i+1, included=True, quality=dict(corners=corners.reshape(-1, 2).tolist())))
    doc['revision'] += 1
    return matrix


def wait_fit(session):
    session.job.join(timeout=20)
    assert not session.busy, 'Fitting timed out'
    assert not session.error, session.error


def test_fit_per_view_rms_export_floor_and_invalidation(tmp_path):
    session, _ = collection(tmp_path)
    matrix = synthetic_views(session, 14)
    session.solve()
    wait_fit(session)
    result = session.doc['result']
    assert result['rms_px'] < .001
    assert len(result['per_view_rms_px']) == 14
    np.testing.assert_allclose(result['camera_matrix'], matrix, atol=.05)
    with pytest.raises(ValueError, match='15'): session.export()
    session.doc['samples'].append(dict(id=15, included=True, quality=session.doc['samples'][0]['quality']))
    session.doc['revision'] += 1
    session.solve()
    wait_fit(session)
    path = session.export()['path']
    with np.load(path) as values:
        assert values['camera_id'] == 4 and not values['independently_validated']
        assert values['image_size'].tolist() == [640, 480]
    session.select(15, False)
    # A replacement fit may run immediately, but its result must use the new subset.
    if session.job: wait_fit(session)
    assert session.doc['result']['count'] == 14
    assert '15' not in session.doc['result']['per_view_rms_px']
    assert not (tmp_path/'camera_measured.npz').exists()


def test_real_per_view_error_identifies_noisy_view(tmp_path):
    session, _ = collection(tmp_path)
    synthetic_views(session)
    rng = np.random.default_rng(7)
    points = np.asarray(session.doc['samples'][-1]['quality']['corners'])
    session.doc['samples'][-1]['quality']['corners'] = (points+rng.normal(0, 2, points.shape)).tolist()
    session.solve()
    wait_fit(session)
    errors = session.doc['result']['per_view_rms_px']
    assert max(errors, key=errors.get) == '15'


def test_workbench_raw_source_role_and_freshness():
    bench = Workbench()
    try:
        with pytest.raises(ValueError): bench.calibration_frame('invalid')
        with pytest.raises(ValueError): bench.calibration_frame('single')
        stream = bench.dual.streams['palm']
        with stream.lock:
            stream.source, stream.camera, stream.running = 'camera', 9, True
            stream._ingest(board(), time.monotonic())
        frame, meta = bench.calibration_frame('palm')
        np.testing.assert_array_equal(frame, board())
        assert meta['camera'] == 9
        stream.source = 'demo'
        with pytest.raises(ValueError): bench.calibration_frame('palm')
        stream.source = 'camera'
        stream.frame_stamp -= 5
        with pytest.raises(ValueError): bench.calibration_frame('palm')
    finally: bench.close()


def charuco_frame():
    master = cb.render(cb.BoardSpec())
    width = 1280
    small = cv2.resize(master, (width, round(master.shape[0]*width/master.shape[1])),
                       interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(small, cv2.COLOR_GRAY2BGR)


def charuco_collection(tmp_path):
    source = Source()
    source.frame = charuco_frame()
    session = Intrinsics(tmp_path, source)
    session.create(dict(role='single', board_kind='charuco', cols=7, rows=5,
                        square_mm=30, camera_label='physical-test-camera'))
    return session, source


def test_charuco_kind_server_params_and_full_detection(tmp_path):
    session, _ = charuco_collection(tmp_path)
    doc = session.doc
    assert doc['board_kind'] == 'charuco'
    assert doc['cols'] == 7 and doc['rows'] == 5 and doc['square_mm'] == 30.0
    assert doc['charuco']['marker_mm'] == 22.5 and doc['charuco']['dictionary'] == 'DICT_4X4_50'
    session.capture()
    quality = session.doc['samples'][0]['quality']
    assert quality['found'] and len(quality['corners']) == 35
    assert sorted(quality['ids']) == list(range(35))
    with pytest.raises(ValueError, match='kind'):
        Intrinsics(tmp_path, Source()).create(dict(role='single', board_kind='ruler',
            cols=6, rows=5, square_mm=30, camera_label='physical-test-camera'))


def test_charuco_fit_with_variable_corner_subsets(tmp_path):
    session, _ = charuco_collection(tmp_path)
    corners3 = np.asarray(cb.build_board(cb.BoardSpec()).getChessboardCorners(), np.float32)
    matrix = np.array([[820., 0, 640], [0, 830., 426], [0, 0, 1]])
    rng = np.random.default_rng(11)
    for i in range(8):
        ids = sorted(rng.choice(35, size=int(rng.integers(18, 36)), replace=False).tolist())
        r = rng.uniform(-.4, .4, 3)
        t = [rng.uniform(-120, -40), rng.uniform(-90, -20), rng.uniform(500, 900)]
        corners, _ = cv2.projectPoints(corners3[np.asarray(ids)], r, np.asarray(t), matrix, np.zeros(5))
        session.doc['samples'].append(dict(id=i+1, included=True,
                                           quality=dict(corners=corners.reshape(-1, 2).tolist(), ids=ids)))
    session.doc['revision'] += 1
    session.solve()
    wait_fit(session)
    result = session.doc['result']
    assert result['rms_px'] < .001
    np.testing.assert_allclose(result['camera_matrix'], matrix, atol=.05)
