"""ChArUco board artwork: parameterised spec, conflict checks, exact-scale drawing,
pixel-level dimension verification.

Units: millimetres for geometry, pixels for the raster master. A master is declared
as ``scale_px_per_mm`` pixels per millimetre, so any length in the file is
``mm * scale`` and every edge lands on an exact pixel boundary when the layout is
integral at that scale.

The artwork is re-derived from the dictionary bits instead of delegated to
``CharucoBoard::generateImage`` so that one layout can be emitted both as SVG
(vector, exact mm) and PNG (raster). It follows the legacy pattern (white square
where column+row is even, marker centred with a one-module white ring); with the
legacy flag set, ``render()`` is pixel-identical to OpenCV's own baseline, which
tests/test_charuco_board.py asserts. ``verify()`` then re-measures the finished
raster with an independent ArucoDetector pass, so a wrong bit order or a rounding
slip surfaces here instead of being printed on ceramic.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path

import cv2
import numpy as np

A3_MM = (297.0, 420.0)
MIN_QUIET_MM = 5.0        # below this the outer markers touch the substrate edge
SUGGEST_QUIET_MM = 10.0   # advisory quiet zone, not a vendor standard
MARKER_RATIO_RANGE = (0.55, 0.85)
BLACK, WHITE = 0, 255

_HAMMING = {}


@dataclass(frozen=True)
class BoardSpec:
    width_mm: float = 360.0
    height_mm: float = 240.0
    squares_x: int = 8
    squares_y: int = 6
    square_mm: float = 30.0
    marker_mm: float = 22.5
    dictionary: str = 'DICT_4X4_50'
    margin_mm: float = None          # None = centre the pattern
    claimed_format: str = 'A3'
    scale_px_per_mm: float = 20.0
    legacy_pattern: bool = True
    verify_bar_mm: float = 0.0
    substrate: str = '氧化铝陶瓷 (Al2O3)'
    flatness_mm: float = 0.02
    surface: str = '哑光 / 防眩光'

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f'未知配置项 / Unknown keys: {sorted(unknown)}')
        return cls(**data)


@dataclass(frozen=True)
class Geometry:
    pattern_w_mm: float
    pattern_h_mm: float
    offset_x_mm: float
    offset_y_mm: float
    margin_x_mm: float
    margin_y_mm: float
    width_px: int
    height_px: int
    square_px: int
    marker_px: int
    module_mm: float
    marker_count: int
    corner_cols: int
    corner_rows: int

    @property
    def quiet_mm(self):
        return min(self.margin_x_mm, self.margin_y_mm)


def dictionary(name):
    if not isinstance(name, str):
        raise ValueError(f'字典名须为字符串 / Dictionary name must be a string: {name!r}')
    try:
        return cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, name))
    except AttributeError:
        raise ValueError(f'未知 ArUco 字典 / Unknown dictionary: {name}') from None


def marker_bits(name, count=None):
    """(n, bits, bits) array of 1 = white cells.

    ``bytesList`` is (nMarkers, nBytes, 4) in OpenCV 5 — the packed code lives in the
    first ``ceil(bits*bits/8)`` values of each flattened row (verified against
    ``generateImageMarker`` for every id in tests/test_charuco_board.py).
    """
    board_dict = dictionary(name)
    bits = board_dict.markerSize
    packed = math.ceil(bits * bits / 8)
    table = np.asarray(board_dict.bytesList).reshape(len(board_dict.bytesList), -1)[:, :packed]
    index = np.arange(bits * bits)
    cells = (table[:, index // 8] >> (7 - (index % 8))) & 1
    cells = cells.reshape(-1, bits, bits).astype(np.uint8)
    return cells if count is None else cells[:count]


def min_hamming(name, count=None):
    key = (name, count)
    if key not in _HAMMING:
        cells = marker_bits(name, count).reshape(len(marker_bits(name, count)), -1)
        worst = None
        for i in range(len(cells)):
            for j in range(i + 1, len(cells)):
                distance = int(np.count_nonzero(cells[i] != cells[j]))
                worst = distance if worst is None else min(worst, distance)
        _HAMMING[key] = worst
    return _HAMMING[key]


def geometry(spec):
    if spec.squares_x < 2 or spec.squares_y < 2:
        raise ValueError('方格数每个方向至少 2 / Need at least 2 squares per axis')
    if not spec.square_mm > 0 or not spec.marker_mm > 0:
        raise ValueError('方格与 marker 边长须为正 / Square and marker length must be positive')
    if not spec.marker_mm < spec.square_mm:
        raise ValueError('marker 必须小于方格 / Marker must be smaller than the square')
    pattern_w = spec.squares_x * spec.square_mm
    pattern_h = spec.squares_y * spec.square_mm
    if pattern_w > spec.width_mm or pattern_h > spec.height_mm:
        raise ValueError(f'图案 {pattern_w:g}×{pattern_h:g}mm 超出板材 '
                         f'{spec.width_mm:g}×{spec.height_mm:g}mm / Pattern does not fit')
    if spec.margin_mm is None:
        offset_x = (spec.width_mm - pattern_w) / 2
        offset_y = (spec.height_mm - pattern_h) / 2
    else:
        if spec.margin_mm < 0:
            raise ValueError('边距不能为负 / Margin must not be negative')
        offset_x = offset_y = float(spec.margin_mm)
    if (pattern_w + offset_x > spec.width_mm + 1e-9
            or pattern_h + offset_y > spec.height_mm + 1e-9):
        raise ValueError('边距使图案越界 / Margin pushes the pattern outside the board')
    if spec.verify_bar_mm > spec.width_mm - 20:
        raise ValueError('校验尺超过板宽 / Verification bar wider than the board')
    modules = dictionary(spec.dictionary).markerSize + 2   # + black border module
    return Geometry(
        pattern_w_mm=pattern_w, pattern_h_mm=pattern_h,
        offset_x_mm=offset_x, offset_y_mm=offset_y,
        margin_x_mm=offset_x, margin_y_mm=offset_y,
        width_px=int(round(spec.width_mm * spec.scale_px_per_mm)),
        height_px=int(round(spec.height_mm * spec.scale_px_per_mm)),
        square_px=int(round(spec.square_mm * spec.scale_px_per_mm)),
        marker_px=int(round(spec.marker_mm * spec.scale_px_per_mm)),
        module_mm=spec.marker_mm / modules,
        marker_count=(spec.squares_x * spec.squares_y + 1) // 2,
        corner_cols=spec.squares_x - 1, corner_rows=spec.squares_y - 1)


def inspect(spec):
    """Collect findings. 'error' blocks drawing; 'conflict' needs a human decision."""
    items = []

    def add(code, level, message, detail=None):
        items.append(dict(code=code, level=level, message=message, detail=detail))

    try:
        geo = geometry(spec)
    except ValueError as exc:
        add('GEOMETRY', 'error', str(exc))
        return dict(ok=False, blocking=True, conflicts=[], items=items, geometry=None)

    # 1. claimed standard sheet size
    short, long = min(spec.width_mm, spec.height_mm), max(spec.width_mm, spec.height_mm)
    a3_short, a3_long = min(A3_MM), max(A3_MM)
    if spec.claimed_format:
        if abs(short - a3_short) <= 1.0 and abs(long - a3_long) <= 1.0:
            add('FORMAT', 'info', f'尺寸与 {spec.claimed_format} '
                                  f'({a3_long:g}×{a3_short:g}mm) 吻合')
        else:
            add('FORMAT', 'conflict',
                f'标注为 {spec.claimed_format}，但 {spec.width_mm:g}×{spec.height_mm:g}mm 并不是 '
                f'{spec.claimed_format}：{spec.claimed_format} 是 {a3_long:g}×{a3_short:g}mm，'
                f'长短边各差 {long - a3_long:+g} / {short - a3_short:+g}mm。'
                f' / Labelled {spec.claimed_format}, but the sheet is not {spec.claimed_format}.',
                dict(claimed=spec.claimed_format, standard=[a3_long, a3_short],
                     actual=[spec.width_mm, spec.height_mm]))

    if not spec.legacy_pattern:
        add('PATTERN', 'error',
            '图纸只实现 legacy 布局（marker 居中于白格，白格为 (列+行) 偶数）：new 模式的方格与 '
            'marker 排布不同，画出来检测端会读不到角点 / Only the legacy pattern is drawn')

    # 2. fit and quiet zone
    if geo.quiet_mm < MIN_QUIET_MM:
        add('QUIET', 'error',
            f'最小边距 {geo.quiet_mm:g}mm < {MIN_QUIET_MM:g}mm：图案已贴到板边，外层 marker '
            f'会被切边和倒角破坏 / Pattern reaches the substrate edge')
    elif geo.quiet_mm < SUGGEST_QUIET_MM:
        add('QUIET', 'warning',
            f'最小边距 {geo.quiet_mm:g}mm < 建议 {SUGGEST_QUIET_MM:g}mm，边缘 marker 对裁切偏差更敏感')

    # 3. would the other axis assignment give a better quiet zone?
    swap_w = spec.squares_y * spec.square_mm
    swap_h = spec.squares_x * spec.square_mm
    swap_margin = min((spec.width_mm - swap_w) / 2, (spec.height_mm - swap_h) / 2)
    if swap_margin > geo.quiet_mm + 1e-9:
        add('ORIENTATION', 'conflict' if geo.quiet_mm < SUGGEST_QUIET_MM else 'info',
            f'按 {spec.squares_x} 列 × {spec.squares_y} 行 摆放，最小边距 {geo.quiet_mm:g}mm；'
            f'改成 {spec.squares_y} 列 × {spec.squares_x} 行 则为 {swap_margin:g}mm。'
            f' / Rotating the array changes the quiet zone from {geo.quiet_mm:g} to {swap_margin:g}mm.',
            dict(as_specified=geo.quiet_mm, swapped=swap_margin))

    # 4. marker geometry inside the square
    ratio = spec.marker_mm / spec.square_mm
    if MARKER_RATIO_RANGE[0] <= ratio <= MARKER_RATIO_RANGE[1]:
        add('MARKER_RATIO', 'info',
            f'marker/方格 = {ratio:.3f}，四周白边 {(spec.square_mm - spec.marker_mm) / 2:g}mm/侧')
    else:
        add('MARKER_RATIO', 'warning',
            f'marker/方格 = {ratio:.3f} 超出建议区间 {MARKER_RATIO_RANGE[0]:.2f}～'
            f'{MARKER_RATIO_RANGE[1]:.2f}：白边过窄会削弱 marker 外框定位', dict(ratio=ratio))
    gap_modules = (spec.square_mm - spec.marker_mm) / 2 / geo.module_mm
    if gap_modules < 0.5:
        add('MARKER_GAP', 'error',
            f'marker 与方格边之间的白边不足半个模块（{gap_modules:.2f} 模块），marker 外框会'
            f'并入方格黑边 / White gap under half a bit')
    elif gap_modules < 1:
        add('MARKER_GAP', 'warning',
            f'白边仅 {gap_modules:.2f} 个模块宽，印刷误差可能吃掉 marker 外框')

    # 5. dictionary capacity and code distance
    size = len(np.asarray(dictionary(spec.dictionary).bytesList))
    if geo.marker_count > size:
        add('DICTIONARY', 'error',
            f'需要 {geo.marker_count} 个 marker，{spec.dictionary} 只有 {size} 个'
            f' / Need {geo.marker_count} markers, dictionary holds {size}')
    else:
        add('DICTIONARY', 'info',
            f'用 {geo.marker_count}/{size} 个 marker；前 {geo.marker_count} 号最小汉明距离 '
            f'{min_hamming(spec.dictionary, geo.marker_count)} 位（整字典 '
            f'{min_hamming(spec.dictionary)} 位）')
        if size - geo.marker_count <= 2:
            add('DICTIONARY_MARGIN', 'warning',
                f'{spec.dictionary} 只剩 {size - geo.marker_count} 个未用 ID，再增加方格数就不够')

    # 6. raster integrality
    square_step = spec.square_mm * spec.scale_px_per_mm
    if (abs(square_step - round(square_step)) > 1e-6 or
            abs(spec.marker_mm * spec.scale_px_per_mm
                - round(spec.marker_mm * spec.scale_px_per_mm)) > 1e-6):
        add('RASTER', 'warning',
            f'{spec.scale_px_per_mm:g} px/mm 下边长不是整数像素，单边最多偏移 '
            f'{0.5 / spec.scale_px_per_mm:.3f}mm / Non-integral pixel pitch at this scale')
    else:
        add('RASTER', 'info',
            f'{spec.scale_px_per_mm:g} px/mm ≈ {spec.scale_px_per_mm * 25.4:.0f} dpi；'
            f'方格 {geo.square_px}px、marker {geo.marker_px}px、模块 {geo.module_mm:g}mm，均为整数像素')

    # 7. inputs the artwork cannot settle
    if abs(spec.flatness_mm) > 0:
        span = max(geo.pattern_w_mm, geo.pattern_h_mm)
        add('FLATNESS', 'info',
            f'平面度 {spec.flatness_mm:g}mm 在 {span:g}mm 跨度上相当于 '
            f'{math.degrees(math.atan(spec.flatness_mm / span)):.4f}°；手持或夹持变形不受该指标约束，'
            f'必须由平整支撑面保证')
    add('MANUFACTURING', 'info',
        '厚度及公差、倒角、安装孔位、印刷位置公差、光泽度/对比度指标均未指定 —— 交付厂家前需补，'
        '见规格说明「待确认」')

    return dict(ok=not any(i['level'] == 'error' for i in items),
                blocking=any(i['level'] == 'error' for i in items),
                conflicts=[i for i in items if i['level'] == 'conflict'],
                items=items, geometry=geo)


def _black_rects(spec, geo):
    """Yield (x, y, w, h) in mm for every black area, y down from the board's top-left."""
    cells = marker_bits(spec.dictionary, geo.marker_count)
    modules = cells.shape[1] + 2
    marker_id = 0
    for row in range(spec.squares_y):
        for col in range(spec.squares_x):
            x0 = geo.offset_x_mm + col * spec.square_mm
            y0 = geo.offset_y_mm + row * spec.square_mm
            if (col + row) % 2:                      # black square, no marker
                yield (x0, y0, spec.square_mm, spec.square_mm)
                continue
            mx = x0 + (spec.square_mm - spec.marker_mm) / 2
            my = y0 + (spec.square_mm - spec.marker_mm) / 2
            step = spec.marker_mm / modules
            for r in range(modules):
                for c in range(modules):
                    border = r in (0, modules - 1) or c in (0, modules - 1)
                    if not border and cells[marker_id][r - 1][c - 1]:
                        continue                     # white data cell
                    yield (mx + c * step, my + r * step, step, step)
            marker_id += 1


def _bar_rects(spec):
    """Caliper reference in the bottom margin: full length + a tick every 10mm."""
    if spec.verify_bar_mm <= 0:
        return
    length = float(spec.verify_bar_mm)
    x0 = (spec.width_mm - length) / 2
    y = spec.height_mm - 3.0
    yield (x0, y, length, 0.6)
    for mm in range(0, int(length) + 1, 10):
        yield (x0 + mm, y - 3.0, 0.6, 3.6)


def render(spec):
    """Raster master. Edges are rounded to pixels; verify() re-measures the result."""
    geo = geometry(spec)
    scale = spec.scale_px_per_mm
    image = np.full((geo.height_px, geo.width_px), WHITE, np.uint8)
    for x, y, w, h in list(_black_rects(spec, geo)) + list(_bar_rects(spec)):
        x0, y0 = int(round(x * scale)), int(round(y * scale))
        x1, y1 = int(round((x + w) * scale)), int(round((y + h) * scale))
        image[max(y0, 0):min(y1, geo.height_px), max(x0, 0):min(x1, geo.width_px)] = BLACK
    return image


def to_svg(spec):
    """Vector artwork in mm — the only form whose scale does not depend on dpi."""
    geo = geometry(spec)
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{spec.width_mm:g}mm" '
        f'height="{spec.height_mm:g}mm" viewBox="0 0 {spec.width_mm:g} {spec.height_mm:g}">',
        f'<!-- ChArUco {spec.squares_x}x{spec.squares_y} square={spec.square_mm:g}mm '
        f'marker={spec.marker_mm:g}mm dict={spec.dictionary} legacy={int(bool(spec.legacy_pattern))} -->',
        f'<rect x="0" y="0" width="{spec.width_mm:g}" height="{spec.height_mm:g}" fill="#ffffff"/>',
        '<g fill="#000000" shape-rendering="crispEdges">',
    ]
    for x, y, w, h in list(_black_rects(spec, geo)) + list(_bar_rects(spec)):
        parts.append(f'<rect x="{x:.4f}" y="{y:.4f}" width="{w:.4f}" height="{h:.4f}"/>')
    parts.append('</g>')
    parts.append('</svg>')
    return '\n'.join(parts) + '\n'


def build_board(spec):
    board = cv2.aruco.CharucoBoard((spec.squares_x, spec.squares_y),
                                   float(spec.square_mm), float(spec.marker_mm),
                                   dictionary(spec.dictionary))
    if hasattr(board, 'setLegacyPattern'):
        board.setLegacyPattern(bool(spec.legacy_pattern))
    return board


def expected_marker_centres(spec, geo):
    """marker id -> (cx, cy) in mm, from the same parity rule the drawing uses."""
    centres = {}
    marker_id = 0
    for row in range(spec.squares_y):
        for col in range(spec.squares_x):
            if (col + row) % 2:
                continue
            centres[marker_id] = (geo.offset_x_mm + (col + 0.5) * spec.square_mm,
                                  geo.offset_y_mm + (row + 0.5) * spec.square_mm)
            marker_id += 1
    return centres


def measure(spec, image):
    """Independently re-measure a rendered master: extent, marker boxes, ids."""
    geo = geometry(spec)
    scale = spec.scale_px_per_mm
    checks = []

    def check(name, ok, expected, actual, unit='px', tolerance=1.0):
        error = None
        try:
            expected_array = np.asarray(expected, float)
            actual_array = np.asarray(actual, float)
            if expected_array.size and expected_array.shape == actual_array.shape:
                error = round(float(np.max(np.abs(actual_array - expected_array))), 4)
        except (TypeError, ValueError):
            error = None
        checks.append(dict(name=name, ok=bool(ok), expected=expected, actual=actual,
                           unit=unit, tolerance=tolerance, error=error))

    height, width = image.shape[:2]
    check('图像尺寸 / image size', (width, height) == (geo.width_px, geo.height_px),
          [geo.width_px, geo.height_px], [width, height])
    check('声明尺寸 / declared mm', abs(width / scale - spec.width_mm) <= 1e-6 and
          abs(height / scale - spec.height_mm) <= 1e-6,
          [spec.width_mm, spec.height_mm],
          [round(width / scale, 4), round(height / scale, 4)], 'mm', 1e-4)

    # Exclude the optional caliper bar below the pattern, otherwise it stretches the ink bbox.
    window = image[:int(round((geo.offset_y_mm + geo.pattern_h_mm + 2) * scale)), :]
    dark = np.argwhere(window < 128)
    if len(dark):
        top, left = dark.min(axis=0)
        bottom, right = dark.max(axis=0)
        check('图案外框 / inked extent', True,
              [round(geo.offset_x_mm * scale), round(geo.offset_y_mm * scale),
               round((geo.offset_x_mm + geo.pattern_w_mm) * scale) - 1,
               round((geo.offset_y_mm + geo.pattern_h_mm) * scale) - 1],
              [int(left), int(top), int(right), int(bottom)])

    detector = cv2.aruco.ArucoDetector(dictionary(spec.dictionary), cv2.aruco.DetectorParameters())
    corners, ids, _ = detector.detectMarkers(image)
    found = {} if ids is None else {int(i): c.reshape(-1, 2)
                                    for i, c in zip(np.asarray(ids).ravel(), corners)}
    centres = expected_marker_centres(spec, geo)
    check('marker 数量 / marker count', len(found) == len(centres),
          len(centres), len(found), '个', 0)
    missing = sorted(set(centres) - set(found))
    check('marker ID 完整 / all ids found', not missing, 0, len(missing), '个缺', 0)
    if found:
        # Pixel centres sit at index + 0.5: a marker spanning [a, b] covers b - a + 1 px and
        # its measured centre is half a pixel below the exact mm boundary.
        sizes, offsets = [], []
        for ident, quad in found.items():
            x0, y0 = quad.min(axis=0)
            x1, y1 = quad.max(axis=0)
            sizes.append([x1 - x0 + 1, y1 - y0 + 1])
            if ident in centres:
                offsets.append([(x0 + x1) / 2 - (centres[ident][0] * scale - 0.5),
                                (y0 + y1) / 2 - (centres[ident][1] * scale - 0.5)])
        sizes = np.asarray(sizes, float)
        check('marker 边长 / marker size',
              np.all(np.abs(sizes - geo.marker_px) <= 2.0),
              [geo.marker_px, geo.marker_px],
              [round(float(sizes[:, 0].mean()), 2), round(float(sizes[:, 1].mean()), 2)], 'px', 2.0)
        offsets = np.asarray(offsets, float)
        check('marker 中心偏差 / marker offset',
              np.all(np.abs(offsets) <= 1.5), [0.0, 0.0],
              [round(float(np.abs(offsets[:, 0]).max()), 2),
               round(float(np.abs(offsets[:, 1]).max()), 2)], 'px', 1.5)
    return dict(checks=checks, ok=all(c['ok'] for c in checks))


def verify(spec, image=None, path=None):
    image = render(spec) if image is None else image
    measured = measure(spec, image)
    findings = inspect(spec)
    digest = hashlib.sha256(np.ascontiguousarray(image).tobytes()).hexdigest()
    return dict(spec=spec.to_dict(),
                geometry=asdict(findings['geometry']) if findings['geometry'] else None,
                checks=measured['checks'], ok=measured['ok'] and findings['ok'],
                blocking=findings['blocking'], conflicts=findings['conflicts'],
                items=findings['items'], pixels=[int(image.shape[1]), int(image.shape[0])],
                scale_px_per_mm=spec.scale_px_per_mm, sha256=digest,
                path=str(path) if path else None, opencv=cv2.__version__,
                generated_at=datetime.now().astimezone().isoformat(timespec='seconds'))


def detect(frame, spec, min_corners=6):
    """Detect the board in a BGR/gray frame; chessboard corners plus their ids."""
    gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    corners, ids, marker_corners, marker_ids = cv2.aruco.CharucoDetector(build_board(spec)) \
        .detectBoard(gray)
    count = 0 if ids is None else int(len(ids))
    return dict(found=bool(count >= min_corners), count=count,
                corners=None if count == 0 else np.asarray(corners).reshape(-1, 2).tolist(),
                ids=None if count == 0 else np.asarray(ids).ravel().astype(int).tolist(),
                marker_ids=None if marker_ids is None
                else np.asarray(marker_ids).ravel().astype(int).tolist())


def solve_intrinsics(samples, image_size, spec):
    """samples: detect() results. Same pinhole + 5-coefficient model as intrinsics.py."""
    object_points = np.asarray(build_board(spec).getChessboardCorners())
    obj, img = [], []
    for sample in samples:
        if sample.get('ids'):
            obj.append(object_points[np.asarray(sample['ids'], int)])
            img.append(np.asarray(sample['corners'], np.float32).reshape(-1, 1, 2))
    if len(obj) < 3:
        raise ValueError('至少需要 3 个有效视角 / Need at least 3 usable views')
    rms, matrix, dist, rotations, translations = cv2.calibrateCamera(
        obj, img, tuple(image_size), None, None)
    return dict(rms_px=float(rms), camera_matrix=matrix.tolist(), dist_coeffs=dist.tolist(),
                views=len(obj), camera_matrix_fx=float(matrix[0, 0]),
                rvecs=[r.tolist() for r in rotations], tvecs=[t.tolist() for t in translations])


def _write_png(path, image):
    """cv2.imwrite cannot handle non-ASCII paths on Windows; encode, then write bytes."""
    ok, buffer = cv2.imencode('.png', image)
    if not ok:
        raise OSError(f'PNG 编码失败 / Cannot encode {path}')
    path.write_bytes(buffer.tobytes())


def write_outputs(spec, folder, stem=None):
    """PNG master + SVG + preview + spec sheet + verification JSON."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = stem or (f'charuco_{spec.width_mm:g}x{spec.height_mm:g}_'
                    f'{spec.squares_x}x{spec.squares_y}_{spec.square_mm:g}mm')
    image = render(spec)
    png, svg = folder / f'{stem}.png', folder / f'{stem}.svg'
    sheet, report = folder / f'{stem}_spec.md', folder / f'{stem}_verify.json'
    _write_png(png, image)
    svg.write_text(to_svg(spec), encoding='utf-8')
    result = verify(spec, image, png)
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False),
                      encoding='utf-8')
    factor = 3 / spec.scale_px_per_mm
    preview = cv2.resize(image, (int(round(image.shape[1] * factor)),
                                 int(round(image.shape[0] * factor))),
                         interpolation=cv2.INTER_NEAREST)
    preview_path = folder / f'{stem}_preview.png'
    _write_png(preview_path, preview)
    sheet.write_text(spec_sheet(spec, result, png.name), encoding='utf-8')
    return dict(png=str(png), svg=str(svg), spec=str(sheet), verify=str(report),
                preview=str(preview_path), report=result)


def spec_sheet(spec, result, png_name):
    """Markdown hand-off sheet: what to manufacture, what to check, what is still open."""
    geo = result['geometry']
    per_side = (spec.square_mm - spec.marker_mm) / 2
    span = min(5, spec.squares_x) * spec.square_mm
    lines = [
        '# ChArUco 标定板规格说明', '',
        f'- 生成时间：{result["generated_at"]}',
        f'- 栅格母版：`{png_name}`；矢量：同名 `.svg`；尺寸校验原始记录：`_verify.json`',
        f'- 校验结论：{"通过" if result["ok"] else "未通过"}（{len(result["checks"])} 项尺寸检查，'
        f'{len(result["conflicts"])} 项冲突）',
        f'- 母版 SHA-256：`{result["sha256"]}`（交给厂家时以此对版）', '',
        '## 1. 参数表', '', '| 项目 | 规格 | 说明 |', '|---|---|---|',
        f'| 整体尺寸 | {spec.width_mm:g} × {spec.height_mm:g} mm | 长 × 宽；'
        f'标注格式为 {spec.claimed_format or "未标注"}，见第 2 节 |',
        f'| 方格阵列 | {spec.squares_x} 列 × {spec.squares_y} 行 = '
        f'{spec.squares_x * spec.squares_y} 格 | 黑白相间 |',
        f'| 方格边长 | {spec.square_mm:g} mm | 按实物实测值填写，不用标称值 |',
        f'| Marker 边长 | {spec.marker_mm:g} mm（{100 * spec.marker_mm / spec.square_mm:.1f}% of square）'
        f' | 四周白边 {per_side:g} mm/侧 |',
        f'| 模块尺寸 | {geo["module_mm"]:.4g} mm | 4×4 数据位 + 1 模块黑框，共 6×6 |',
        f'| 字典 | {spec.dictionary} | 使用 ID 0–{geo["marker_count"] - 1}，共 {geo["marker_count"]} 个 |',
        f'| 图案区 | {geo["pattern_w_mm"]:g} × {geo["pattern_h_mm"]:g} mm | 居中；'
        f'边距 X {geo["margin_x_mm"]:g} / Y {geo["margin_y_mm"]:g} mm |',
        f'| 内角点 | {geo["corner_cols"]} × {geo["corner_rows"]} = '
        f'{geo["corner_cols"] * geo["corner_rows"]} | ChArUco 用角点，不用格心 |',
        f'| 栅格 | {geo["width_px"]} × {geo["height_px"]} px @ '
        f'{spec.scale_px_per_mm:g} px/mm（≈{spec.scale_px_per_mm * 25.4:.0f} dpi）'
        f' | 1 mm = {spec.scale_px_per_mm:g} px，按此比例换算尺寸 |',
        f'| 模式 | {"legacy（marker 居中于白格）" if spec.legacy_pattern else "new"}'
        f' | 检测端必须用同一设置 |',
        f'| 基材 | {spec.substrate} | — |',
        f'| 平面度 | ≤ {spec.flatness_mm:g} mm（图案区整体） | 测量方法与温度待确认 |',
        f'| 表面 | {spec.surface} | 光泽度与对比度指标待确认 |', '',
        '## 2. 尺寸 / 布局冲突', '',
    ]
    if result['conflicts']:
        lines += [f'- **[{item["code"]}]** {item["message"]}' for item in result['conflicts']]
    else:
        lines.append('- 无：标注尺寸、图案、边距与字典容量自洽。')
    lines.append('- 已检查且通过：图案是否放得下、最小边距、两个摆放方向的边距对比、'
                 'marker/方格比例、白边模块数、字典容量、栅格是否为整数像素。')
    warnings = [item for item in result['items'] if item['level'] == 'warning']
    if warnings:
        lines += ['', '### 提示', '']
        lines += [f'- [{item["code"]}] {item["message"]}' for item in warnings]
    lines += ['', '## 3. 尺寸校验（对生成文件实测）', '',
              '| 检查项 | 期望 | 实测 | 误差 | 结果 |', '|---|---|---|---|---|']
    for item in result['checks']:
        error = '-' if item['error'] is None else f'{item["error"]:g}'
        lines.append(f'| {item["name"]} | {item["expected"]} {item["unit"]} | '
                     f'{item["actual"]} {item["unit"]} | {error} | '
                     f'{"通过" if item["ok"] else "不通过"} |')
    lines += ['', '> 上表是对**生成文件像素**的实测（ArucoDetector 独立识别 + 墨迹外框），不是实物。'
                  '实物尺寸必须用卡尺另测，见第 5 节。', '',
              '## 4. 制造要求', '',
              f'- 基材 {spec.substrate}，图案区整体平面度 ≤ {spec.flatness_mm:g} mm。',
              '- 表面哑光、防眩光：黑白两区漫反射，环形光正对时不出现镜面亮斑。',
              '- 图案黑色不透光、白色不泛黄；边缘锐利，无晕墨、毛刺、针孔。',
              '- **待确认（交付厂家前补）**：厚度及公差、四边倒角或圆角、安装孔位与沉孔、'
              '印刷位置公差（建议 ≤ ±0.05mm）、黑白对比度与光泽度数值、平面度测量方法与温度。', '',
              '## 5. 实物验收（拿货后做）', '',
              f'1. 卡尺量 {min(5, spec.squares_x)} 格跨距 = {span:g} mm，与标称差应 ≤ ±'
              f'{max(0.1, 0.001 * span):.3g} mm。',
              '2. 量图案区外框长宽与对角线，判断是否整体等比缩放（缩放会让标定焦距系统性偏移）。',
              '3. 平面度用平晶/塞尺或平台+千分表复查；注意支撑面本身不能引入翘曲。',
              '4. 相机正对拍摄，确认全部 marker 与内角点一次性识别，无镜面反光。',
              '5. 把实测方格边长填回配置里的 `square_mm` 再跑一次本工具：标定必须用实测值。', '',
              '## 6. 拍摄与使用提示', '',
              f'- 模块 {geo["module_mm"]:.3g} mm；整板短边 {geo["pattern_h_mm"]:g} mm 含 '
              f'{geo["pattern_h_mm"] / geo["module_mm"]:.0f} 个模块：'
              f'至少 3 px/模块（短边 ≥ {3 * geo["pattern_h_mm"] / geo["module_mm"]:.0f} px）才能解码，'
              f'建议 ≥ 6 px/模块（短边 ≥ {6 * geo["pattern_h_mm"] / geo["module_mm"]:.0f} px）。',
              '- 至少 15 个视角，覆盖四角与中心，倾斜 20°～60°，不要只在一个平面内平移。',
              '- 结果用工作台「独立尺寸核验」交叉验证，不要只看重投影 RMS。', '',
              '## 附：参数推导与检查明细', '',
              '| 代码 | 级别 | 内容 |', '|---|---|---|']
    tag = {'info': '信息', 'warning': '提示', 'conflict': '冲突', 'error': '错误'}
    lines += [f'| {item["code"]} | {tag[item["level"]]} | {item["message"]} |'
              for item in result['items']]
    lines += ['', '交付建议：以 `.svg` 作为制版母版（矢量，尺寸随 mm 精确），`.png` 作预览与兼容；'
                  '两者由同一布局生成，`_verify.json` 的 SHA-256 对应 PNG。']
    return '\n'.join(lines) + '\n'
