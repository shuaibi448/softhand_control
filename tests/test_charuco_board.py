"""ChArUco board artwork: bit layout, conflict detection, exact-scale drawing, synthetic calibration."""
import json
import re
from pathlib import Path

import cv2
import numpy as np
import pytest

from object_grasp import charuco_board as cb

SPEC = cb.BoardSpec()
FAST = dict(scale_px_per_mm=8.0)      # integral pitch at 8 px/mm: 240 / 180 / 30 px


def fast(**overrides):
    return cb.BoardSpec(**{**SPEC.to_dict(), **FAST, **overrides})


def test_marker_bits_match_opencv_for_every_id():
    grid = cb.marker_bits('DICT_4X4_50')
    assert grid.shape == (50, 4, 4)
    for ident in range(50):
        marker = cv2.aruco.generateImageMarker(cb.dictionary('DICT_4X4_50'), ident, 60)
        modules = (marker.reshape(6, 10, 6, 10).mean(axis=(1, 3)) > 127).astype(np.uint8)
        assert (modules[1:-1, 1:-1] == grid[ident]).all(), f'id {ident} bit layout differs'
        assert not modules[0].any() and not modules[:, 0].any(), 'outer border must be black'


def test_default_geometry_matches_the_requested_specification():
    geo = cb.geometry(SPEC)
    assert (geo.pattern_w_mm, geo.pattern_h_mm) == (240.0, 180.0)
    assert (geo.offset_x_mm, geo.offset_y_mm) == (60.0, 30.0)
    assert geo.quiet_mm == 30.0
    assert geo.marker_count == 24              # markers only live in white squares
    assert (geo.corner_cols, geo.corner_rows) == (7, 5)
    assert geo.module_mm == pytest.approx(3.75)
    assert (geo.width_px, geo.height_px) == (7200, 4800)
    assert (geo.square_px, geo.marker_px) == (600, 450)


def test_default_spec_reports_a3_as_a_conflict_and_the_real_a3_as_clean():
    report = cb.inspect(SPEC)
    codes = {(item['code'], item['level']) for item in report['items']}
    assert ('FORMAT', 'conflict') in codes
    detail = next(i for i in report['items'] if i['code'] == 'FORMAT')['detail']
    assert detail['standard'] == [420.0, 297.0] and detail['actual'] == [360.0, 240.0]
    assert not report['blocking']               # a documentation conflict must not stop artwork

    a3 = cb.BoardSpec(width_mm=420.0, height_mm=297.0)
    assert not [i for i in cb.inspect(a3)['items'] if i['code'] == 'FORMAT'
                and i['level'] == 'conflict']


def test_array_order_that_hits_the_edge_blocks_and_suggests_rotating():
    report = cb.inspect(cb.BoardSpec(squares_x=6, squares_y=8))
    assert report['blocking']
    quiet = next(i for i in report['items'] if i['code'] == 'QUIET')
    assert quiet['level'] == 'error'
    rotate = next(i for i in report['items'] if i['code'] == 'ORIENTATION')
    assert rotate['level'] == 'conflict' and rotate['detail']['swapped'] == 30.0


def test_overflow_bad_marker_and_thin_gap_are_blocking():
    assert cb.inspect(cb.BoardSpec(squares_x=13))['blocking']          # 390mm > 360mm
    assert cb.inspect(cb.BoardSpec(marker_mm=30.0))['blocking']        # marker == square
    report = cb.inspect(cb.BoardSpec(marker_mm=29.0))                  # 0.5mm gap/侧
    assert report['blocking']
    assert any(i['code'] == 'MARKER_GAP' and i['level'] == 'error' for i in report['items'])


def test_small_margin_warns_but_still_draws():
    report = cb.inspect(cb.BoardSpec(margin_mm=8.0))
    assert not report['blocking']
    assert any(i['code'] == 'QUIET' and i['level'] == 'warning' for i in report['items'])


def test_dictionary_capacity_is_checked():
    report = cb.inspect(cb.BoardSpec(width_mm=420.0, height_mm=420.0,
                                     squares_x=12, squares_y=10))
    assert (12 * 10 + 1) // 2 == 60
    assert any(i['code'] == 'DICTIONARY' and i['level'] == 'error' for i in report['items'])


def test_marker_ratio_and_dictionary_distance_are_reported():
    report = cb.inspect(fast())
    ratio = next(i for i in report['items'] if i['code'] == 'MARKER_RATIO')
    assert '0.750' in ratio['message']
    dictionary = next(i for i in report['items'] if i['code'] == 'DICTIONARY')
    assert '24/50' in dictionary['message']
    assert cb.min_hamming('DICT_4X4_50', 24) == 5
    assert cb.min_hamming('DICT_4X4_50') == 4


def test_rendered_master_is_binary_exact_scale_and_verified():
    spec = fast()
    image = cb.render(spec)
    assert image.shape == (240 * 8, 360 * 8)
    assert set(np.unique(image)) == {0, 255}
    assert image[10, 10] == 255                                  # margin is white
    assert image[30 * 8 + 5, 60 * 8 + 5] == 255                   # (0,0) is a white square
    assert image[30 * 8 + 5, 90 * 8 + 5] == 0                     # (1,0) is a black square
    result = cb.verify(spec, image)
    assert result['ok'], [c for c in result['checks'] if not c['ok']]
    assert all(check['ok'] for check in result['checks'])
    assert result['sha256'] and result['pixels'] == [2880, 1920]


def test_verification_rejects_a_wrongly_scaled_master():
    spec = fast()
    image = cv2.resize(cb.render(spec), None, fx=1.02, fy=1.02, interpolation=cv2.INTER_NEAREST)
    result = cb.measure(spec, image)
    assert not result['ok']
    assert not next(c for c in result['checks'] if c['name'].startswith('图像尺寸'))['ok']


def test_verification_rejects_a_missing_marker():
    spec = fast()
    image = cb.render(spec)
    # Wipe marker 0 out of the artwork, leaving its white square behind.
    geo = cb.geometry(spec)
    centre = cb.expected_marker_centres(spec, geo)[0]
    scale = spec.scale_px_per_mm
    half = geo.marker_px // 2 - 2
    cx, cy = int(round(centre[0] * scale)), int(round(centre[1] * scale))
    image[cy - half:cy + half, cx - half:cx + half] = 255
    result = cb.measure(spec, image)
    assert not result['ok']
    assert not next(c for c in result['checks'] if 'ID 完整' in c['name'])['ok']


def test_svg_reproduces_the_raster():
    spec = fast()
    svg = cb.to_svg(spec)
    assert svg.startswith('<?xml') and 'width="360mm"' in svg and 'height="240mm"' in svg
    rects = [tuple(float(v) for v in match) for match in
             re.findall(r'<rect x="([-\d.]+)" y="([-\d.]+)" width="([-\d.]+)" '
                        r'height="([-\d.]+)"/>', svg)]
    canvas = np.full((240 * 8, 360 * 8), 255, np.uint8)
    for x, y, w, h in rects:
        canvas[int(round(y * 8)):int(round((y + h) * 8)),
               int(round(x * 8)):int(round((x + w) * 8))] = 0
    assert np.array_equal(canvas, cb.render(spec)), f'SVG has {len(rects)} rects'


def test_spec_dict_round_trip_and_unknown_keys():
    assert cb.BoardSpec.from_dict(SPEC.to_dict()) == SPEC
    with pytest.raises(ValueError):
        cb.BoardSpec.from_dict({'widht_mm': 360})


def renders(spec, poses, camera_matrix):
    """Perspective-correct synthetic views of the planar board (no lens distortion)."""
    width, height = camera_matrix[0, 2] * 2, camera_matrix[1, 2] * 2
    texture = cb.render(spec)
    plane = np.array([[0., 0., 0.], [spec.width_mm, 0., 0.],
                      [spec.width_mm, spec.height_mm, 0.], [0., spec.height_mm, 0.]])
    source = np.array([[0., 0.], [texture.shape[1], 0.],
                       [texture.shape[1], texture.shape[0]], [0., texture.shape[0]]], np.float32)
    frames = []
    for rvec, tvec in poses:
        projected, _ = cv2.projectPoints(plane, np.asarray(rvec, np.float64),
                                         np.asarray(tvec, np.float64), camera_matrix, None)
        target = projected.reshape(-1, 2).astype(np.float32)
        homography = cv2.getPerspectiveTransform(source, target)
        frames.append(cv2.warpPerspective(texture, homography, (int(width), int(height)),
                                         flags=cv2.INTER_LINEAR, borderValue=230))
    return frames


def test_detection_and_intrinsics_recover_a_synthetic_camera():
    spec = fast()
    matrix = np.array([[1150., 0., 1440.], [0., 1150., 960.], [0., 0., 1.]])
    poses = []
    for tilt, spin, dx, dy, depth in [(0, 0, 0, 0, 420), (0.5, 0, -70, -40, 400),
                                     (-0.45, 0.2, 60, 30, 430), (0.35, -0.4, -50, 55, 380),
                                     (0.2, 0.45, 45, -55, 410), (-0.3, -0.25, -30, -20, 450)]:
        poses.append(([tilt, spin, 0.0], [dx, dy, depth]))
    frames = renders(spec, poses, matrix)
    samples = [cb.detect(frame, spec) for frame in frames]
    assert all(sample['found'] for sample in samples), [s['count'] for s in samples]
    assert all(len(sample['ids']) >= 20 for sample in samples)
    fit = cb.solve_intrinsics(samples, (2880, 1920), spec)
    assert fit['views'] == len(poses)
    assert fit['rms_px'] < 1.0
    assert fit['camera_matrix_fx'] == pytest.approx(1150.0, rel=0.02)
    assert fit['camera_matrix'][1][1] == pytest.approx(1150.0, rel=0.02)


def test_artwork_is_pixel_identical_to_opencv_generate_image():
    """The vector/raster pair must agree with OpenCV's own board, not just with itself."""
    spec = fast()
    geo = cb.geometry(spec)
    scale = spec.scale_px_per_mm
    pattern = cb.render(spec)[int(round(geo.offset_y_mm * scale)):
                              int(round((geo.offset_y_mm + geo.pattern_h_mm) * scale)),
                              int(round(geo.offset_x_mm * scale)):
                              int(round((geo.offset_x_mm + geo.pattern_w_mm) * scale))]
    official = cb.build_board(spec).generateImage(
        (pattern.shape[1], pattern.shape[0]), marginSize=0, borderBits=1)
    difference = int((pattern != official).sum())
    assert difference == 0, f'{difference} px differ from CharucoBoard::generateImage'


def test_new_pattern_is_refused_because_only_legacy_is_drawn():
    report = cb.inspect(cb.BoardSpec(legacy_pattern=False))
    assert report['blocking']
    assert any(i['code'] == 'PATTERN' and i['level'] == 'error' for i in report['items'])


def test_legacy_pattern_flag_reaches_the_board():
    assert cb.build_board(SPEC).getLegacyPattern() is True
    assert cb.build_board(cb.BoardSpec(legacy_pattern=False)).getLegacyPattern() is False


def test_write_outputs_produces_master_svg_sheet_and_report(tmp_path):
    outputs = cb.write_outputs(fast(), tmp_path)
    for key in ('png', 'svg', 'spec', 'verify', 'preview'):
        assert Path(outputs[key]).exists(), key
    report = json.loads(Path(outputs['verify']).read_text(encoding='utf-8'))
    assert report['ok'] and len(report['checks']) == 7
    assert report['conflicts'][0]['code'] == 'FORMAT'
    sheet = Path(outputs['spec']).read_text(encoding='utf-8')
    assert '规格说明' in sheet and 'A3' in sheet and '实物验收' in sheet
    assert report['sha256'] in sheet
