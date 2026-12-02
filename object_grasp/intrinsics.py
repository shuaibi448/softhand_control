"""Resumable chessboard collection. Quality hints are not accuracy probabilities."""
from __future__ import annotations

import base64
from contextlib import suppress
import copy
from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

import cv2
import numpy as np
from . import charuco_board as cb
from .validation import IndependentValidation

MIN_EXPORT = 15

_CHARUCO_CONFIG = Path(__file__).resolve().parents[1] / 'config' / 'charuco_board.json'


def charuco_spec(doc):
    """BoardSpec for charuco sessions, else None. Tolerates hand-edited session files."""
    data = doc.get('charuco')
    if not isinstance(data, dict):
        return None
    fields = set(cb.BoardSpec.__dataclass_fields__)
    try:
        return cb.BoardSpec(**{k: data[k] for k in fields & set(data)})
    except (TypeError, ValueError):
        return None


def _default_charuco_spec():
    """As-built parameters live in config/charuco_board.json (measured 2026-12-01)."""
    try:
        return cb.BoardSpec.from_dict(json.loads(_CHARUCO_CONFIG.read_text(encoding='utf-8')))
    except (OSError, ValueError):
        return cb.BoardSpec()


def analyze(frame, cols, rows, previous=(), spec=None):
    """Classic chessboard by default; ChArUco when a spec is given.

    ChArUco views may show a subset of corners (min 6); ``ids`` maps each
    detected corner to its board object point for variable-corner fitting.
    """
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    ids = None
    if spec is not None:
        detected = cb.detect(frame, spec, min_corners=6)
        found = detected['found']
        corners = np.asarray(detected['corners'], np.float32).reshape(-1, 2) if found else None
        ids = detected['ids'] if found else None
    else:
        found, corners = cv2.findChessboardCorners(
            gray, (cols, rows), cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE | cv2.CALIB_CB_FAST_CHECK)
        if not found:
            # The user's borderless 10x8 paper board fails the classic detector.
            # SB operates on the same full-resolution image and returns subpixel corners.
            found, corners = cv2.findChessboardCornersSB(gray, (cols, rows), cv2.CALIB_CB_NORMALIZE_IMAGE)
        else:
            corners = cv2.cornerSubPix(gray, corners, (5, 5), (-1, -1),
                                      (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_MAX_ITER, 30, .001))
    result = {'found': bool(found), 'score': None, 'warnings': [], 'corners': None, 'ids': ids}
    if not found:
        result['warnings'] = ['未找到完整棋盘 / Full chessboard not detected']
        return result
    points = corners.reshape(-1, 2)
    hull = cv2.convexHull(points.astype(np.float32))
    area = float(cv2.contourArea(hull) / gray.size)
    mask = np.zeros(gray.shape, np.uint8)
    cv2.fillConvexPoly(mask, hull.astype(np.int32), 255)
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    sharpness = float(lap[mask > 0].var())
    w, h = gray.shape[1], gray.shape[0]
    edge = float(np.min(np.column_stack((points[:, 0], points[:, 1], w-1-points[:, 0], h-1-points[:, 1]))))
    novelty = 1.
    for old in previous:
        old = np.asarray(old, np.float32).reshape(-1, 2)
        novelty = min(novelty, float(min(np.linalg.norm(points-old, axis=1).mean(),
                                         np.linalg.norm(points-old[::-1], axis=1).mean()) / np.hypot(w, h)))
    warnings = []
    if sharpness < 80: warnings.append('可能模糊，请稳住并对焦 / Possible blur; steady and focus')
    if area < .04: warnings.append('棋盘偏小，请靠近 / Board is small; move closer')
    if edge < 8: warnings.append('角点靠近边缘，请检查完整性 / Corners near edge; check full board')
    if novelty < .025: warnings.append('与已选视角相似，请改变位置或倾斜 / Similar view; move or tilt board')
    # Deliberately exposed heuristic; not a probability, precision or export gate.
    score = round(100 * (.45*min(sharpness/160, 1) + .25*min(area/.12, 1)
                         + .15*min(edge/16, 1) + .15*min(novelty/.08, 1)))
    result.update(corners=points.tolist(), ids=ids, sharpness=round(sharpness, 1),
                  area_percent=round(area*100, 2),
                  edge_px=round(edge, 1), novelty=round(novelty, 4), score=score, warnings=warnings)
    return result


class Intrinsics:
    def __init__(self, root, source):
        self.root = Path(root)
        self.source = source  # returns a raw fresh frame plus provenance; never opens devices
        self.lock = threading.RLock()
        self.doc = None
        self.folder = None
        self.live = None
        self.live_at = 0.
        self.busy = False
        self.error = ''
        self.job = None
        self.validation = IndependentValidation()

    def _write(self):
        temp = self.folder / ('session-' + uuid.uuid4().hex + '.tmp')
        target = self.folder / 'session.json'
        try:
            temp.write_text(json.dumps(self.doc, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
            for delay in (.02, .05, .1):
                try:
                    os.replace(temp, target)
                    return
                except PermissionError as exc:
                    if getattr(exc, 'winerror', None) not in (5, 32, 33):
                        raise
                    # Windows can temporarily deny replacement while another reader has the file open.
                    time.sleep(delay)
            os.replace(temp, target)
        finally:
            with suppress(OSError):
                temp.unlink(missing_ok=True)

    def _editable(self):
        if self.busy: raise ValueError('正在试算，请稍候 / Calibration is being calculated')
        if self.doc is None: raise ValueError('请先新建或恢复采集 / Create or resume a collection first')

    def create(self, args):
        with self.lock:
            if self.busy: raise ValueError('正在试算 / Calculation in progress')
            kind = args.get('board_kind', 'chessboard')
            if kind not in ('chessboard', 'charuco'):
                raise ValueError('未知棋盘类型 / Unknown board kind')
            cols, rows, square = args.get('cols'), args.get('rows'), args.get('square_mm')
            charuco = None
            if kind == 'charuco':
                # Server-side config is authoritative (measured values), never the client form.
                spec = _default_charuco_spec()
                charuco = spec.to_dict()
                cols, rows, square = spec.squares_x - 1, spec.squares_y - 1, spec.square_mm
            else:
                if type(cols) is not int or type(rows) is not int or not 2 <= cols <= 20 or not 2 <= rows <= 20:
                    raise ValueError('内角点行列须为2～20的整数 / Inner corner counts must be integers from 2 to 20')
                if type(square) not in (float, int) or not np.isfinite(square) or not 0 < square <= 1000:
                    raise ValueError('请填写方格实测边长 / Enter the measured square size in mm')
            label = args.get('camera_label', '').strip()
            if not label or len(label) > 160:
                raise ValueError('请填写物理相机标识（型号/标签） / Enter a physical camera label')
            role = args.get('role')
            frame, meta = self.source(role)
            ident = datetime.now().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:8]
            doc = dict(id=ident, role=role, camera_label=label, camera_id=meta['camera'],
                       image_size=[frame.shape[1], frame.shape[0]], cols=cols, rows=rows,
                       square_mm=float(square), samples=[], revision=0, result=None,
                       board_kind=kind, charuco=charuco,
                       independent_validation=False, model='opencv_pinhole_5_distortion_coefficients')
            folder = self.root / ident
            folder.mkdir(parents=True)
            old = self.doc, self.folder
            self.doc, self.folder = doc, folder
            try: self._write()
            except Exception:
                self.doc, self.folder = old
                raise
            self.live = None
            self.error = ''
            return {'path': str(folder)}

    def resume(self, ident, confirmed):
        with self.lock:
            if self.busy: raise ValueError('正在试算 / Calculation in progress')
            if confirmed is not True:
                raise ValueError('须确认相同物理相机、焦距和分辨率 / Confirm same physical camera, focus and resolution')
            doc, folder = self.read_group(ident)
            self.doc, self.folder, self.live = doc, folder, None
            self.error = ''

    def read_group(self, ident, role=None):
        if not isinstance(ident, str) or not re.fullmatch(r'\d{8}_\d{6}_[a-f0-9]{8}', ident):
            raise ValueError('无效采集编号 / Invalid collection ID')
        folder = self.root / ident
        doc = json.loads((folder / 'session.json').read_text(encoding='utf-8'))
        if doc['id'] != ident or (role is not None and doc['role'] != role):
            raise ValueError('标定组与相机角色不符')
        return doc, folder

    def view_group(self, scope, group):
        if scope is None or (self.doc and self.doc['role'] == scope and group in (None, self.doc['id'])):
            return self.doc, self.folder, True
        if group is None:
            return None, None, False
        doc, folder = self.read_group(group, scope)
        return doc, folder, False

    def _frame(self):
        frame, meta = self.source(self.doc['role'])
        if meta['camera'] != self.doc['camera_id'] or [frame.shape[1], frame.shape[0]] != self.doc['image_size']:
            raise ValueError('设备编号或分辨率改变，请恢复原设置或新建采集 / Camera index or resolution changed')
        return frame, meta

    def _analyze(self):
        frame, meta = self._frame()
        spec = charuco_spec(self.doc)
        quality = analyze(frame, self.doc['cols'], self.doc['rows'],
                          [s['quality']['corners'] for s in self.doc['samples'] if s['included']],
                          spec=spec)
        preview = frame.copy()
        if quality['found']:
            if spec is not None:
                for x, y in quality['corners']:
                    cv2.circle(preview, (int(round(x)), int(round(y))), 5, (0, 220, 0), 2)
            else:
                cv2.drawChessboardCorners(preview, (self.doc['cols'], self.doc['rows']),
                                         np.asarray(quality['corners'], np.float32).reshape(-1, 1, 2), True)
        # Only the browser preview/thumbnail is JPEG; saved measurements use native PNG.
        ok, jpeg = cv2.imencode('.jpg', preview)
        if not ok: raise ValueError('预览编码失败 / Preview encoding failed')
        self.live = dict(quality=quality, meta=meta, jpeg=base64.b64encode(jpeg).decode(),
                         image_size=self.doc['image_size'])
        self.live_at = time.monotonic()
        return frame, quality, meta, preview

    def capture(self):
        with self.lock:
            self._editable()
            frame, quality, meta, preview = self._analyze()
            if not quality['found']: raise ValueError('未检测到完整棋盘，未采集 / Full board required; no photo captured')
            _, current = self._frame()
            if current['epoch'] != meta['epoch'] or time.monotonic()-meta['received_monotonic'] > .8:
                raise ValueError('检测期间画面过期或来源改变，请重试 / Frame expired or source changed during detection')
            ident = max((s['id'] for s in self.doc['samples']), default=0) + 1
            # Never overwrite an orphan left by an interrupted earlier write.
            name = f'view_{ident:04d}_{uuid.uuid4().hex[:8]}.png'
            ok, png = cv2.imencode('.png', frame)
            if not ok: raise ValueError('照片编码失败 / Photo encoding failed')
            with (self.folder / name).open('xb') as out: out.write(png.tobytes())
            thumb = cv2.resize(preview, (200, max(1, round(200*frame.shape[0]/frame.shape[1]))))
            _, jpeg = cv2.imencode('.jpg', thumb)
            sample = dict(id=ident, file=name, included=True, quality=quality, source=meta,
                          thumbnail=base64.b64encode(jpeg).decode(), captured_at=datetime.now().astimezone().isoformat())
            self._mutate(lambda: self.doc['samples'].append(sample))
            self.live = None
        if self.count() >= 5: self.solve()

    def _mutate(self, change):
        old = copy.deepcopy(self.doc)
        try:
            change()
            self.doc['revision'] += 1
            self.doc['result'] = None
            self._write()
        except Exception:
            self.doc = old
            raise

    def select(self, ident=None, included=None):
        with self.lock:
            self._editable()
            if ident is None:
                sample = next((s for s in reversed(self.doc['samples']) if s['included']), None)
                included = False
            else:
                sample = next((s for s in self.doc['samples'] if s['id'] == ident), None)
            if sample is None or type(included) is not bool: raise ValueError('请选择有效照片 / Select a valid photo')
            self._mutate(lambda: sample.update(included=included))
            self.live = None
        if self.count() >= 5: self.solve()

    def count(self):
        return sum(s['included'] for s in self.doc['samples']) if self.doc else 0

    def solve(self):
        with self.lock:
            self._editable()
            if self.count() < 5: raise ValueError('至少5个视角才可预估；导出仍需15张 / Five views for preview; 15 required for export')
            doc, folder = copy.deepcopy(self.doc), self.folder
            self.busy, self.error = True, ''
            self.job = threading.Thread(target=self._solve, args=(doc, folder), daemon=True)
            self.job.start()

    def _solve(self, doc, folder):
        try:
            samples = [s for s in doc['samples'] if s['included']]
            spec = charuco_spec(doc)
            if spec is not None:
                # ChArUco: per-view corner subsets, ids map onto the fixed board points.
                corners3 = np.asarray(cb.build_board(spec).getChessboardCorners(), np.float32)
                if any(not s['quality'].get('ids') for s in samples):
                    raise ValueError('采集数据缺少角点编号，请重新采集 / Saved views lack corner ids')
                objs = [corners3[np.asarray(s['quality']['ids'], int)] for s in samples]
            else:
                obj = np.zeros((doc['cols']*doc['rows'], 3), np.float32)
                obj[:, :2] = np.mgrid[0:doc['cols'], 0:doc['rows']].T.reshape(-1, 2) * doc['square_mm']
                objs = [obj.copy() for _ in samples]
            points = [np.asarray(s['quality']['corners'], np.float32).reshape(-1, 1, 2) for s in samples]
            rms, matrix, dist, rotations, translations = cv2.calibrateCamera(
                objs, points, tuple(doc['image_size']), None, None)
            if not all(np.isfinite(x).all() for x in (np.asarray(rms), matrix, dist)) or matrix[0, 0] <= 0 or matrix[1, 1] <= 0:
                raise ValueError('结果退化，请补充不同位置和倾斜视角 / Degenerate fit; add varied views')
            errors = {}
            for sample, obj, observed, r, t in zip(samples, objs, points, rotations, translations):
                predicted, _ = cv2.projectPoints(obj, r, t, matrix, dist)
                errors[str(sample['id'])] = float(np.sqrt(np.mean(np.sum((observed-predicted)**2, axis=2))))
            result = dict(rms_px=float(rms), per_view_rms_px=errors, camera_matrix=matrix.tolist(),
                          dist_coeffs=dist.tolist(), revision=doc['revision'], count=len(samples),
                          independent_validation=False)
            with self.lock:
                if self.folder == folder and self.doc['revision'] == doc['revision']:
                    self.doc['result'] = result
                    try: self._write()
                    except Exception:
                        self.doc['result'] = None
                        raise
        except Exception as exc:
            with self.lock: self.error = f'试算失败 / Fit failed: {exc}'
        finally:
            with self.lock: self.busy = False

    def export(self):
        with self.lock:
            self._editable()
            result = self.doc['result']
            if self.count() < MIN_EXPORT or not result or result['revision'] != self.doc['revision']:
                raise ValueError('至少15张已选照片且试算成功才可导出 / Need 15 selected views and a current fit')
            # Export a unique candidate; never activate or replace a measured calibration.
            path = self.folder / ('candidate_' + uuid.uuid4().hex[:8] + '.npz')
            with path.open('xb') as out:
                np.savez(out, camera_matrix=result['camera_matrix'], dist_coeffs=result['dist_coeffs'],
                         image_size=self.doc['image_size'], camera_id=self.doc['camera_id'],
                         rms=result['rms_px'], independently_validated=False,
                         camera_label=self.doc['camera_label'], square_mm=self.doc['square_mm'])
            return {'path': str(path)}

    def snapshot(self, live=False, preview_role=None, scope=None, group=None):
        with self.lock:
            document, _, editable = self.view_group(scope, group)
            problem = ''
            source_preview = None
            if editable and self.doc and live and preview_role in (None, self.doc['role']):
                try:
                    # Check freshness even if a cached analysis is still displayed.
                    self._frame()
                    if self.live is None or time.monotonic()-self.live_at > .5: self._analyze()
                except Exception as exc:
                    self.live = None
                    problem = str(exc)
            if live and preview_role in ('single', 'palm', 'elbow') and (
                    not editable or not self.doc or preview_role != self.doc['role'] or self.live is None):
                try:
                    frame, meta = self.source(preview_role)
                    ok, jpeg = cv2.imencode('.jpg', frame)
                    if ok:
                        source_preview = dict(jpeg=base64.b64encode(jpeg).decode('ascii'), meta=meta,
                                              image_size=[frame.shape[1], frame.shape[0]])
                except Exception as exc:
                    problem = str(exc)
            doc = copy.deepcopy(document)
            if doc:
                for sample in doc['samples']: sample['quality'].pop('corners', None)
            sessions = []
            if self.root.exists():
                for path in sorted(self.root.glob('*/session.json'), reverse=True):
                    try:
                        item = json.loads(path.read_text(encoding='utf-8'))
                        if scope is not None and item['role'] != scope:
                            continue
                        sessions.append(dict(id=item['id'], camera_label=item['camera_label'], role=item['role'],
                                             count=sum(s['included'] for s in item['samples'])))
                    except (OSError, ValueError, KeyError): continue
                    if len(sessions) >= 50: break
            return dict(session=doc, live=copy.deepcopy(self.live) if editable and live and self.doc and preview_role in (None, self.doc['role']) else None,
                        source_preview=source_preview, sessions=sessions, editable=editable,
                        busy=self.busy, error=(self.error if editable else '') or problem,
                        selected=sum(s['included'] for s in doc['samples']) if doc else 0, min_export=MIN_EXPORT)
