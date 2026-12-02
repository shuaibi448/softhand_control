"""Offline Depth-Anything-V2 probe: depth previews and a measured-distance error table.

Runs inside the torch environment (yolov8_cap), not the MediaPipe host. The error
table is the stage-2 acceptance artifact; points come from manual tape measurements.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def sample_raw(relative, x, y, radius=1):
    """Median of 1/relative in a small window; damps single-pixel noise."""
    height, width = relative.shape
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError(f'像素坐标超出图像 / Pixel outside image: ({x}, {y})')
    x0, x1 = max(0, x-radius), min(width, x+radius+1)
    y0, y1 = max(0, y-radius), min(height, y+radius+1)
    window = np.asarray(relative[y0:y1, x0:x1], np.float64)
    window = window[window > 0]
    if window.size == 0 or not np.isfinite(window).all():
        raise ValueError('测点附近无有效深度值 / No valid depth values near the point')
    return float(np.median(1.0/window))


def fit_affine(raws, measured_mm):
    """Least squares depth = a*raw + b (raw = 1/relative). Exact with two points."""
    if len(raws) != len(measured_mm) or len(raws) < 2:
        raise ValueError('至少需要两个测点且数量一致 / Need at least two matching points')
    raws = np.asarray(raws, np.float64)
    measured = np.asarray(measured_mm, np.float64)
    if not (np.isfinite(raws).all() and np.isfinite(measured).all()):
        raise ValueError('测点数据含非有限值 / Non-finite measurement input')
    if np.any(measured <= 0):
        raise ValueError('实测距离须为正数 / Measured distances must be positive')
    design = np.column_stack([raws, np.ones_like(raws)])
    solution, *_ = np.linalg.lstsq(design, measured, rcond=None)
    a, b = (float(v) for v in solution)
    predicted = a*raws + b
    errors = predicted - measured
    report = {'a': a, 'b': b, 'rms_mm': float(np.sqrt(np.mean(errors**2))),
              'max_abs_err_mm': float(np.max(np.abs(errors)))}
    if len(raws) >= 3:
        loo = []
        for i in range(len(raws)):
            keep = [j for j in range(len(raws)) if j != i]
            sub, *_ = np.linalg.lstsq(design[keep], measured[keep], rcond=None)
            loo.append(float(abs(sub[0]*raws[i]+sub[1] - measured[i])))
        report['leave_one_out_max_abs_err_mm'] = float(max(loo))
    return a, b, report


def parse_points(path):
    document = json.loads(Path(path).read_text(encoding='utf-8'))
    points = document.get('points') if isinstance(document, dict) else document
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError('测点文件须含至少两个点 / Point file needs at least two points')
    clean = []
    for item in points:
        if not isinstance(item, dict) or not isinstance(item.get('pixel'), list) or len(item['pixel']) != 2:
            raise ValueError('每个测点须含 pixel: [x, y] / Each point needs pixel: [x, y]')
        x, y = item['pixel']
        measured = item.get('measured_mm', item.get('measured'))
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or not isinstance(measured, (int, float)):
            raise ValueError('坐标与实测距离须为数字 / Pixel and measured values must be numbers')
        clean.append({'pixel': [int(x), int(y)], 'measured_mm': float(measured)})
    return clean


def read_image(path):
    import cv2
    # cv2.imread cannot open non-ASCII paths on Windows; decode from bytes instead.
    data = np.fromfile(str(path), np.uint8)
    frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError(f'无法读取图片 / Cannot read image: {path}')
    return frame


def save_preview(relative, path):
    import cv2
    finite = relative[np.isfinite(relative)]
    lo, hi = np.percentile(finite, 2), np.percentile(finite, 98)
    if hi <= lo:
        hi = lo + 1e-6
    clipped = np.clip((np.asarray(relative, np.float32)-lo)/(hi-lo), 0, 1)
    colored = cv2.applyColorMap((clipped*255).astype(np.uint8), cv2.COLORMAP_TURBO)
    ok, encoded = cv2.imencode(Path(path).suffix, colored)
    if not ok:
        raise ValueError(f'预览编码失败 / Preview encoding failed: {path}')
    encoded.tofile(str(path))


def run_selftest():
    """Fit machinery on synthetic data: must recover the generator parameters."""
    rng = np.random.default_rng(7)
    a_true, b_true = 520.0, 90.0
    measured = rng.uniform(250, 900, 8)
    raws = (measured - b_true)/a_true
    a, b, report = fit_affine(raws, measured.tolist())
    assert abs(a - a_true) < 1e-6 and abs(b - b_true) < 1e-6, report
    window = np.array([1.0, 1.0, 50.0, 1.0])
    assert abs(median_raw_from_values(window) - 1.0) < 1e-9
    print(f'SELFTEST PASS a={a} b={b} rms={report["rms_mm"]:.2e}mm')


def median_raw_from_values(values):
    values = np.asarray([v for v in values if v > 0], np.float64)
    if values.size == 0:
        raise ValueError('无有效深度值 / No valid depth values')
    return float(np.median(1.0/values))


def main():
    parser = argparse.ArgumentParser(description='Depth Anything V2 depth probe (relative depth + measured-point fit)')
    parser.add_argument('--image', action='append', default=[], help='输入图片，可重复 / Input image, repeatable')
    parser.add_argument('--video', help='输入视频 / Input video')
    parser.add_argument('--video-frames', type=int, default=3, help='视频采样帧数 / Frames to sample')
    parser.add_argument('--points', help='测点JSON（含pixel与measured_mm） / Points JSON with pixel and measured_mm')
    parser.add_argument('--input-size', type=int, default=518)
    parser.add_argument('--encoder', default='vits', choices=['vits', 'vitb', 'vitl'])
    parser.add_argument('--ckpt', default=None, help='权重路径，缺省downloads/vits / Checkpoint path')
    parser.add_argument('--out', default=None, help='输出目录 / Output directory')
    parser.add_argument('--selftest', action='store_true', help='仅验证拟合算法 / Validate the fitting machinery only')
    args = parser.parse_args()

    if args.selftest:
        run_selftest()
        return

    import cv2
    import time
    from object_grasp.depth_worker import DEFAULT_CKPT, ENCODER_CONFIG, load_model

    images = [Path(p) for p in args.image]
    if not images and not args.video:
        parser.error('请提供 --image 或 --video / Provide --image or --video')
    if not 224 <= args.input_size <= 1036 or args.input_size % 14:
        parser.error('input_size 须为14的倍数 / input_size must be a multiple of 14')

    out = Path(args.out) if args.out else ROOT / 'logs/object_grasp/depth_probe' / time.strftime('%Y%m%d_%H%M%S')
    out.mkdir(parents=True, exist_ok=True)
    ckpt = Path(args.ckpt) if args.ckpt else DEFAULT_CKPT
    with __import__('contextlib').redirect_stdout(sys.stderr):
        model = load_model(ckpt, args.encoder)

    points = parse_points(args.points) if args.points else None

    def process(frame, name):
        started = time.monotonic()
        relative = model.infer_image(frame[:, :, ::-1], args.input_size)
        elapsed = int((time.monotonic() - started)*1000)
        np.save(out / (name + '_relative.npy'), relative.astype(np.float32), allow_pickle=False)
        save_preview(relative, out / (name + '_preview.png'))
        stats = {'image': name, 'elapsed_ms': elapsed, 'input_size': args.input_size,
                 'encoder': args.encoder, 'checkpoint': ckpt.name,
                 'relative_range': [float(relative.min()), float(relative.max())]}
        print(json.dumps(stats, ensure_ascii=False))
        (out / (name + '_stats.json')).write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
        return relative

    for path in images:
        frame = read_image(path)
        relative = process(frame, path.stem)

    if args.video:
        capture = cv2.VideoCapture(args.video)
        if not capture.isOpened():
            raise ValueError(f'无法打开视频 / Cannot open video: {args.video}')
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        stride = max(1, total // max(1, args.video_frames)) if total else 1
        saved = 0
        index = -1
        while saved < args.video_frames:
            ok, frame = capture.read()
            if not ok:
                break
            index += 1
            if index % stride:
                continue
            process(frame, f'video_frame_{index:06d}')
            saved += 1
        capture.release()

    if points:
        height, width = relative.shape
        for point in points:
            if not (0 <= point['pixel'][0] < width and 0 <= point['pixel'][1] < height):
                raise ValueError(f"测点超出图像 / Point outside image: {point['pixel']}")
        raws = [sample_raw(relative, p['pixel'][0], p['pixel'][1]) for p in points]
        measured = [p['measured_mm'] for p in points]
        a, b, report = fit_affine(raws, measured)
        rows = []
        for point, raw in zip(points, raws):
            fitted = a*raw + b
            rows.append({'pixel_x': point['pixel'][0], 'pixel_y': point['pixel'][1],
                         'raw_inverse': round(raw, 6), 'fitted_mm': round(fitted, 1),
                         'measured_mm': point['measured_mm'],
                         'abs_err_mm': round(abs(fitted - point['measured_mm']), 1),
                         'rel_err_pct': round(100*abs(fitted - point['measured_mm'])/point['measured_mm'], 2)})
        with (out / 'error_table.csv').open('w', newline='', encoding='utf-8-sig') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        summary = dict(report, points=rows, note='depth_mm = a / relative + b；实测值须为沿光轴的Z距离 / measured values must be axial Z distance')
        (out / 'fit_report.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
        print('FIT ' + json.dumps({k: report[k] for k in report}, ensure_ascii=False))
        print('TABLE ' + json.dumps(rows, ensure_ascii=False))


if __name__ == '__main__':
    main()
