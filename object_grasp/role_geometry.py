"""Use a reviewed intrinsic fit and labelled markers, in the camera that observed both."""
from pathlib import Path
import json
import math
import re

import cv2
import numpy as np

from .legacy_geometry import make_aruco_detector, detect_markers, marker_pose
from .validation import fit_key


FINGER_NAMES = {"thumb": "拇指", "index": "食指", "middle": "中指", "ring": "无名指"}


def approve(parent, args):
    with parent.lock:
        parent._editable()
        doc = parent.doc
        tolerance = args.get('tolerance_mm')
        if args.get('confirmed') is not True or type(tolerance) not in (float, int) or not math.isfinite(tolerance) or tolerance <= 0:
            raise ValueError('请填写任务允许的毫米误差并确认已核对实物')
        if doc['role'] not in ('palm', 'elbow') or not doc['result'] or parent.count() < 15:
            raise ValueError('须选定已试算的手心或手肘采集组')
        key = fit_key(doc)
        errors = []
        for path in parent.folder.glob('validation/*/*.json'):
            if path.name == 'photo.json':
                continue
            rec = json.loads(path.read_text(encoding='utf-8'))
            if rec.get('confirmed') and rec.get('fit_key') == key:
                errors.append(rec['absolute_error_mm'])
        if not errors or not all(math.isfinite(v) and 0 <= v <= tolerance for v in errors):
            raise ValueError('当前拟合缺少合格的独立尺测记录')
        payload = dict(fit_key=key, tolerance_mm=tolerance, max_error_mm=max(errors),
                       role=doc['role'], camera_label=doc['camera_label'], count=len(errors))
        path = parent.folder / 'reviewed.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)
        return {'path': str(path), 'profile_id': doc['id']}


class RoleGeometry:
    def __init__(self, root, role, camera, binding, *, replay=False):
        ident = binding.get('session')
        if not isinstance(ident, str) or not re.fullmatch(r'\d{8}_\d{6}_[a-f0-9]{8}', ident):
            raise ValueError('请填写标定采集组编号')
        if replay and 'recorded_profile' in binding:
            snapshot = binding['recorded_profile']
            if not isinstance(snapshot, dict) or not all(isinstance(snapshot.get(k), dict) for k in ('fit', 'review')):
                raise ValueError('录像标定快照不完整')
            doc, review = snapshot['fit'], snapshot['review']
        else:
            folder = Path(root) / ident
            doc = json.loads((folder / 'session.json').read_text(encoding='utf-8'))
            review = json.loads((folder / 'reviewed.json').read_text(encoding='utf-8'))
        if (binding.get('confirmed') is not True or doc.get('id') != ident or not doc.get('result') or doc['role'] != role
                or doc['camera_id'] != camera or doc['camera_label'] != binding.get('label')
                or review['fit_key'] != fit_key(doc)):
            raise ValueError('标定组与角色、相机、物理标签或已审核版本不符')
        self.recorded_profile = {
            'fit': {key: doc[key] for key in ('id', 'revision', 'role', 'camera_id', 'camera_label', 'image_size', 'result')},
            'review': review,
        }
        self.size = tuple(doc['image_size'])
        self.matrix = np.asarray(doc['result']['camera_matrix'], dtype=float)
        self.dist = np.asarray(doc['result']['dist_coeffs'], dtype=float)
        self.version = {'session': ident, 'revision': doc['revision'], 'role': role,
                        'label': doc['camera_label'], 'max_error_mm': review['max_error_mm']}
        self.marker_ids = binding.get('marker_ids')
        self.fingertips = {}
        if self.marker_ids is not None:
            side = binding.get('marker_mm')
            if (not isinstance(self.marker_ids, list) or len(self.marker_ids) != 2 or
                    any(type(i) is not int or not 0 <= i < 50 for i in self.marker_ids)
                    or self.marker_ids[0] == self.marker_ids[1]
                    or type(side) not in (int, float) or not math.isfinite(side) or side <= 0):
                raise ValueError('请提供不同的掌部和物体标签 ID 及两者相同的实测黑框边长')
            self.fingertips = binding.get('fingertips') or {}
            if (not isinstance(self.fingertips, dict) or
                    any(k not in FINGER_NAMES or type(v) is not int or not 0 <= v < 50
                        for k,v in self.fingertips.items()) or
                    len(set(self.marker_ids + list(self.fingertips.values()))) != 2 + len(self.fingertips)):
                raise ValueError('指尖标记须属于已知手指，ID 唯一且与掌部、物体不同')
            self.marker_side = side / 1000
            self.dictionary, self.detector = make_aruco_detector('DICT_4X4_50')

    def measure(self, frame, pixel=None):
        if (frame.shape[1], frame.shape[0]) != self.size:
            raise ValueError('实际图像分辨率与已审核标定不符')
        result = {'profile': self.version, 'ray_xy': None, 'object_in_palm_mm': None}
        if pixel is not None:
            points = np.array([[pixel]], dtype=float)
            result['ray_xy'] = cv2.undistortPoints(points, self.matrix, self.dist).ravel().tolist()
        if self.marker_ids is None:
            return result
        corners, ids, _ = detect_markers(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), self.dictionary, self.detector)
        if ids is None:
            return result
        result['fingertips_px'] = {}
        for finger, tag in self.fingertips.items():
            hits = np.flatnonzero(ids.flatten() == tag)
            if len(hits) == 1:
                result['fingertips_px'][finger] = corners[hits[0]].reshape(4,2).mean(axis=0).tolist()
        poses = []
        for wanted in self.marker_ids:
            hits = np.flatnonzero(ids.flatten() == wanted)
            if len(hits) != 1:
                return result
            pose = marker_pose(corners[hits[0]], self.marker_side, self.matrix, self.dist)
            if pose is None or not np.isfinite(pose).all() or pose[1].ravel()[2] <= 0:
                return result
            poses.append(pose)
        rotation, _ = cv2.Rodrigues(poses[0][0])
        relative_mm = 1000 * rotation.T @ (poses[1][1] - poses[0][1])
        result['object_in_palm_mm'] = relative_mm.ravel().tolist()
        object_rotation, _ = cv2.Rodrigues(poses[1][0])
        result['object_rotation_in_palm'] = (rotation.T @ object_rotation).tolist()
        result['palm_in_camera_mm'] = (1000*poses[0][1]).ravel().tolist()
        result['palm_rotation_in_camera'] = rotation.tolist()
        result['reference_marker'], result['object_marker'] = self.marker_ids
        return result
