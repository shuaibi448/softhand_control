"""Known-geometry independent checks; no physical hardware."""
import copy
import json
import time

import cv2
import numpy as np
import pytest

from object_grasp.intrinsics import Intrinsics
from object_grasp.validation import plane_points


def seeded(parent_dir):
    frame = np.full((480, 640, 3), 180, np.uint8)
    for row in range(6):
        for col in range(7):
            frame[90+row*40:90+(row+1)*40, 160+col*40:160+(col+1)*40] = 255*((row+col)%2)
    def source(role):
        return frame.copy(), dict(camera=4, epoch=2, sequence=100,
                                  received_monotonic=time.monotonic(), role=role)
    parent = Intrinsics(parent_dir, source)
    parent.create(dict(role='single', cols=6, rows=5, square_mm=23.7, camera_label='SYNTHETIC ONLY'))
    parent.doc['samples'] = [dict(id=i, included=True) for i in range(15)]
    parent.doc['result'] = dict(revision=0, count=15, rms_px=.1,
                               camera_matrix=[[800., 0., 320.], [0., 800., 240.], [0., 0., 1.]],
                               dist_coeffs=[[0., 0., 0., 0., 0.]], independent_validation=False)
    parent._write()
    return parent, frame


def capture(parent):
    return parent.validation.capture(parent, dict(confirmed=True))['validation']['photo']


def args(photo, known=59.25):
    return dict(capture_id=photo['id'], points=[[200., 400.], [300., 400.]], known_mm=known, confirmed=True)


def test_tilted_distorted_camera_round_trip_and_wrong_distortion():
    matrix = np.array([[900., 0, 640], [0, 880, 360], [0, 0, 1]])
    dist = np.array([.15, -.08, .001, -.002, .02])
    rotation = np.array([.25, -.4, .1]); translation = np.array([-60., -80., 600.])
    world = np.array([[200., 110., 0.], [300., 110., 0.]])
    image, _ = cv2.projectPoints(world, rotation, translation, matrix, dist)
    recovered = plane_points(image.reshape(2, 2), matrix, dist, rotation, translation)
    assert np.allclose(world, recovered, atol=1e-4)
    wrong = plane_points(image.reshape(2, 2), matrix, np.zeros(5), rotation, translation)
    assert abs(np.linalg.norm(wrong[1]-wrong[0])-100) > .1


def test_capture_and_measure_preserve_fit_pixels_and_separate_records(tmp_path):
    parent, frame = seeded(tmp_path)
    original = copy.deepcopy(parent.doc)
    before = (parent.folder/'session.json').read_bytes()
    photo = capture(parent)
    folder = parent.folder/'validation'/photo['id']
    assert np.array_equal(cv2.imdecode(np.fromfile(folder/'photo.png', np.uint8), cv2.IMREAD_COLOR), frame)
    first = parent.validation.measure(parent, args(photo))
    assert first['measurement']['measured_mm'] == pytest.approx(59.25, abs=.02)
    assert first['measurement']['absolute_error_mm'] < .02
    second = parent.validation.measure(parent, args(photo, 100))
    assert second['measurement']['measured_mm'] == first['measurement']['measured_mm']
    assert second['measurement']['signed_error_mm'] == pytest.approx(-40.75, abs=.02)
    assert parent.doc == original and (parent.folder/'session.json').read_bytes() == before
    assert not parent.doc['result']['independent_validation']
    assert len(parent.validation.snapshot(parent)['history']) == 2
    saved = json.loads(next(p for p in folder.glob('*.json') if p.name!='photo.json').read_text(encoding='utf-8'))
    assert saved['capture_id'] == photo['id']


@pytest.mark.parametrize('change', [dict(known_mm=0), dict(known_mm=True), dict(known_mm=float('nan')),
    dict(points=[[1, 1], [1, 1]]), dict(points=[[-1, 5], [10, 5]]),
    dict(points=[[2000, 5], [10, 5]]), dict(points=[[True, 5], [10, 5]]),
    dict(points=[[1, float('nan')], [10, 5]]), dict(points=[[1, 2]]),
    dict(confirmed=False), dict(capture_id='old-photo')])
def test_invalid_measurement_is_not_saved(tmp_path, change):
    parent, _ = seeded(tmp_path);photo = capture(parent)
    payload = args(photo);payload.update(change)
    with pytest.raises(ValueError): parent.validation.measure(parent, payload)
    assert not parent.validation.snapshot(parent)['history']


def test_fit_change_rejects_old_photo_and_retains_historical_evidence(tmp_path):
    parent, _ = seeded(tmp_path);photo = capture(parent)
    parent.validation.measure(parent, args(photo))
    parent.doc['result']['camera_matrix'][0][0] += 1
    with pytest.raises(ValueError, match='重新拍摄'): parent.validation.measure(parent, args(photo))
    snapshot = parent.validation.snapshot(parent)
    assert snapshot['photo'] is None and not snapshot['history'][0]['current_fit']


def test_capture_requires_fit_confirmation_freshness_and_same_size(tmp_path):
    parent, frame = seeded(tmp_path)
    with pytest.raises(ValueError, match='确认'): parent.validation.capture(parent, {})
    parent.doc['result'] = None
    with pytest.raises(ValueError, match='15张'): capture(parent)
    parent, frame = seeded(tmp_path/'another')
    source = parent.source
    parent.source = lambda role: (frame[:200].copy(), source(role)[1])
    with pytest.raises(ValueError, match='分辨率改变'): capture(parent)
    parent.source = lambda role: (frame.copy(), dict(source(role)[1], received_monotonic=time.monotonic()-2))
    with pytest.raises(ValueError, match='过期'): capture(parent)


def test_missing_board_does_not_create_evidence(tmp_path):
    parent, frame = seeded(tmp_path);source = parent.source
    parent.source = lambda role: (np.zeros_like(frame), source(role)[1])
    with pytest.raises(ValueError, match='完整棋盘'): capture(parent)
    assert not (parent.folder/'validation').exists()


def test_exact_frame_used_for_fitting_is_rejected(tmp_path):
    parent, frame = seeded(tmp_path)
    _, meta = parent.source('single')
    parent.doc['samples'][0]['source'] = meta.copy()
    parent.source = lambda role: (frame.copy(), meta.copy())
    with pytest.raises(ValueError, match='同一帧'): capture(parent)
    assert not (parent.folder/'validation').exists()
