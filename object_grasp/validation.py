"""Independent planar length checks, with immutable calibration/photo evidence."""
import base64
import copy
from datetime import datetime
import hashlib
import json
import time
import uuid

import cv2
import numpy as np

from . import charuco_board as cb


def plane_points(pixels, matrix, dist, rvec, tvec):
    """Intersect undistorted camera rays with the chessboard's Z=0 plane, in mm."""
    normalized = cv2.undistortPoints(np.asarray(pixels, np.float64).reshape(-1, 1, 2),
                                     np.asarray(matrix, np.float64), np.asarray(dist, np.float64))
    rotation, _ = cv2.Rodrigues(np.asarray(rvec, np.float64))
    origin = -rotation.T @ np.asarray(tvec, np.float64).reshape(3)
    rays = np.column_stack((normalized.reshape(-1, 2), np.ones(len(normalized)))) @ rotation
    if np.any(np.abs(rays[:, 2]) < 1e-8):
        raise ValueError('测量射线接近平行于棋盘，请减小倾斜角度')
    distance = -origin[2] / rays[:, 2]
    if np.any(distance <= 0) or not np.isfinite(distance).all():
        raise ValueError('测量点无法投影到相机前方的棋盘平面')
    return origin + distance[:, None] * rays


def fit_key(doc):
    return hashlib.sha256(json.dumps([doc['id'], doc['revision'], doc['image_size'],
                                      doc['result']], sort_keys=True, allow_nan=False).encode()).hexdigest()


def validation_history(folder, doc):
    rows = []
    if folder is None:
        return rows
    key = fit_key(doc) if doc.get('result') else None
    for path in sorted((folder / 'validation').glob('*/*.json'), reverse=True):
        if path.name == 'photo.json':
            continue
        try:
            item = json.loads(path.read_text(encoding='utf-8'))
            item['path'] = str(path)
            item['current_fit'] = item['fit_key'] == key
            rows.append(item)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(rows, key=lambda item: item.get('measured_at', ''), reverse=True)


class IndependentValidation:
    def __init__(self):
        self.pending = None
        self.owner = None

    def _fit(self, parent):
        parent._editable()
        doc = parent.doc
        result = doc.get('result')
        if parent.count() < 15 or not result or result.get('revision') != doc['revision']:
            raise ValueError('请先完成至少15张标定照片并取得当前试算结果')
        return doc

    def _current(self, parent):
        doc = self._fit(parent)
        if self.owner != parent.folder or not self.pending or self.pending['fit_key'] != fit_key(doc):
            raise ValueError('请重新拍摄核验照片；采集组或标定参数已改变')
        return self.pending

    def capture(self, parent, args):
        from .intrinsics import analyze, charuco_spec
        with parent.lock:
            doc = self._fit(parent)
            if args.get('confirmed') is not True:
                raise ValueError('请确认新照片独立于拟合、尺子与棋盘共面且对焦状态一致')
            frame, meta = parent._frame()
            for sample in doc['samples']:
                old = sample.get('source', {})
                if (old.get('received_monotonic') == meta['received_monotonic'] and
                        old.get('epoch') == meta['epoch'] and old.get('sequence') == meta['sequence']):
                    raise ValueError('当前仍是标定采集用过的同一帧，请等待新画面后重拍核验照片')
            spec = charuco_spec(doc)
            quality = analyze(frame, doc['cols'], doc['rows'], spec=spec)
            if not quality['found']:
                raise ValueError('核验照片未识别到完整棋盘，请调整取景后重拍')
            _, current = parent._frame()
            if current['epoch'] != meta['epoch'] or time.monotonic()-meta['received_monotonic'] > .8:
                raise ValueError('检测期间画面过期或来源改变，请重拍核验照片')
            result = doc['result']
            matrix = np.asarray(result['camera_matrix'], np.float64)
            dist = np.asarray(result['dist_coeffs'], np.float64)
            if spec is not None:
                corners3 = np.asarray(cb.build_board(spec).getChessboardCorners(), np.float64)
                obj = corners3[np.asarray(quality['ids'], int)]
            else:
                obj = np.zeros((doc['cols']*doc['rows'], 3), np.float64)
                obj[:, :2] = np.mgrid[:doc['cols'], :doc['rows']].T.reshape(-1, 2)*doc['square_mm']
            observed = np.asarray(quality['corners'], np.float64).reshape(-1, 1, 2)
            ok, rvec, tvec = cv2.solvePnP(obj, observed, matrix, dist)
            if not ok or not np.isfinite(rvec).all() or not np.isfinite(tvec).all():
                raise ValueError('棋盘平面估计失败，请改变视角后重拍')
            rotation, _ = cv2.Rodrigues(rvec)
            if np.any((obj @ rotation.T + tvec.reshape(3))[:, 2] <= 0):
                raise ValueError('棋盘平面位置无效，请重拍')
            projected, _ = cv2.projectPoints(obj, rvec, tvec, matrix, dist)
            rms = float(np.sqrt(np.mean(np.sum((projected-observed)**2, axis=2))))
            ok_png, png = cv2.imencode('.png', frame)
            ok_jpg, jpg = cv2.imencode('.jpg', frame)
            if not ok_png or not ok_jpg:
                raise ValueError('核验照片编码失败')
            record = dict(id=uuid.uuid4().hex, session_id=doc['id'], fit_key=fit_key(doc),
                          captured_at=datetime.now().astimezone().isoformat(), source=meta,
                          image_size=doc['image_size'], cols=doc['cols'], rows=doc['rows'],
                          square_mm=doc['square_mm'], board_kind=doc.get('board_kind', 'chessboard'),
                          ids=quality.get('ids'),
                          calibration=copy.deepcopy(result),
                          rvec=rvec.tolist(), tvec=tvec.tolist(), pose_rms_px=rms,
                          corners=quality['corners'], confirmed=True,
                          note='尺子须与棋盘共面；角点仅用于估计此照片的平面，实测长度不参与估计。')
            folder = parent.folder / 'validation' / record['id']
            folder.mkdir(parents=True)
            with (folder / 'photo.png').open('xb') as out:
                out.write(png.tobytes())
            with (folder / 'photo.json').open('x', encoding='utf-8') as out:
                json.dump(record, out, ensure_ascii=False, allow_nan=False, indent=2)
            self.pending = dict(record, jpeg=base64.b64encode(jpg).decode('ascii'))
            self.owner = parent.folder
            return dict(ok=True, validation=self.snapshot(parent), path=str(folder))

    def measure(self, parent, args):
        with parent.lock:
            record = self._current(parent)
            if args.get('capture_id') != record['id']:
                raise ValueError('核验照片已改变，请在当前冻结照片重新选点')
            if args.get('confirmed') is not True:
                raise ValueError('请确认尺子刻度面与棋盘共面且对焦状态一致')
            points = args.get('points')
            if (not isinstance(points, list) or len(points) != 2 or
                    any(not isinstance(p, list) or len(p) != 2 or
                        any(type(v) not in (int, float) or not np.isfinite(v) for v in p) for p in points)):
                raise ValueError('请在冻结照片中选择两个有效端点')
            points = np.asarray(points, np.float64)
            width, height = record['image_size']
            if np.any(points < 0) or np.any(points[:, 0] > width-1) or np.any(points[:, 1] > height-1):
                raise ValueError('端点超出核验照片范围')
            if np.linalg.norm(points[0]-points[1]) < 2:
                raise ValueError('两个端点太近，请选取较长的尺子刻度段')
            known = args.get('known_mm')
            if type(known) not in (int, float) or not np.isfinite(known) or not 0 < known <= 100000:
                raise ValueError('实测长度须为大于0且不超过100000的毫米数')
            fit = record['calibration']
            world = plane_points(points, fit['camera_matrix'], fit['dist_coeffs'], record['rvec'], record['tvec'])
            measured = float(np.linalg.norm(world[1]-world[0]))
            error = measured-known
            measurement = dict(id=uuid.uuid4().hex, capture_id=record['id'], fit_key=record['fit_key'],
                               measured_at=datetime.now().astimezone().isoformat(), points=points.tolist(),
                               plane_points_mm=world.tolist(), known_mm=float(known), measured_mm=measured,
                               signed_error_mm=error, absolute_error_mm=abs(error),
                               relative_error_percent=100*abs(error)/known, confirmed=True,
                               automatic_acceptance=False)
            path = parent.folder / 'validation' / record['id'] / (measurement['id']+'.json')
            with path.open('x', encoding='utf-8') as out:
                json.dump(measurement, out, ensure_ascii=False, allow_nan=False, indent=2)
            return dict(ok=True, measurement=measurement, path=str(path), validation=self.snapshot(parent))

    def snapshot(self, parent, scope=None, group=None):
        with parent.lock:
            doc, folder, editable = parent.view_group(scope, group)
            valid = bool(editable and doc and doc.get('result') and self.owner == folder and
                         self.pending and self.pending['fit_key'] == fit_key(doc))
            return dict(photo=copy.deepcopy(self.pending) if valid else None,
                        history=validation_history(folder, doc)[:20])
