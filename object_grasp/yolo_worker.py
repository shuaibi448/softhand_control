"""Isolated YOLO CPU inference. Binary stdin frames, framed JSON stdout only."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def read_exact(stream, length):
    parts = bytearray()
    while len(parts) < length:
        chunk = stream.read(length - len(parts))
        if not chunk:
            raise EOFError('Inference pipe closed')
        parts.extend(chunk)
    return bytes(parts)


def send(document):
    data = json.dumps(document, ensure_ascii=False, allow_nan=False).encode('utf-8')
    sys.stdout.buffer.write(struct.pack('!I', len(data)) + data)
    sys.stdout.buffer.flush()


def candidates_from_result(result, target_class, image_size):
    """Normalize genuine YOLO boxes; preserve ambiguity instead of choosing one."""
    width, height = image_size
    candidates = []
    if result.boxes is None:
        return candidates
    for box, score, category in zip(result.boxes.xyxy.tolist(), result.boxes.conf.tolist(), result.boxes.cls.tolist()):
        label = str(result.names[int(category)])
        if label != target_class:
            continue
        x1, y1, x2, y2 = box
        x1, x2 = max(0., min(width-1., x1)), max(0., min(width-1., x2))
        y1, y2 = max(0., min(height-1., y1)), max(0., min(height-1., y2))
        if x2 <= x1 or y2 <= y1:
            continue
        candidates.append({'label': label, 'confidence': round(float(score), 4), 'detector': 'yolo',
                           'center': [round((x1+x2)/2, 2), round((y1+y2)/2, 2)],
                           'bbox': [round(x1), round(y1), round(x2-x1), round(y2-y1)],
                           'area_px': round((x2-x1)*(y2-y1), 1)})
    return sorted(candidates, key=lambda item: item['area_px'], reverse=True)


def marker_observations(frame, calibration_path, marker_size_mm, camera):
    import cv2
    import numpy as np
    from object_grasp import legacy_geometry as geometry
    with np.load(calibration_path, allow_pickle=False) as saved:
        if not {'camera_matrix', 'dist_coeffs', 'image_size', 'camera_id'}.issubset(saved.files):
            raise ValueError('新标定须包含内参、畸变、分辨率与相机编号 / Measured calibration metadata is incomplete')
    with contextlib.redirect_stdout(sys.stderr):
        matrix, distortion, _, size = geometry.load_camera_matrix(
            str(calibration_path), frame.shape[1], frame.shape[0], camera_id=camera)
        geometry.check_frame_size((frame.shape[1], frame.shape[0]), (frame.shape[1], frame.shape[0]), size)
    dictionary, detector = geometry.make_aruco_detector('DICT_4X4_50')
    corners, ids, _ = geometry.detect_markers(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), dictionary, detector)
    markers = []
    if ids is not None:
        for points, marker_id in zip(corners, ids.flatten()):
            pose = geometry.marker_pose(points, marker_size_mm/1000, matrix, distortion)
            if pose is None:
                continue
            rvec, tvec = pose
            xyz = tvec.flatten()*1000
            if not np.isfinite(xyz).all() or xyz[2] <= 0:
                continue
            markers.append({'id': int(marker_id), 'camera_xyz_mm': xyz.round(2).tolist(),
                            'distance_mm': round(float(np.linalg.norm(xyz)), 2),
                            'rotation_vector': rvec.flatten().tolist(),
                            'tilt_deg': round(geometry.marker_tilt_deg(rvec), 2),
                            'center': np.mean(points.reshape(4, 2), axis=0).tolist(),
                            'frame': 'camera', 'object_association_verified': False})
    return markers


def main():
    import numpy as np
    with contextlib.redirect_stdout(sys.stderr):
        from ultralytics import YOLO
        model = YOLO(str(ROOT / 'object_grasp/assets/yolov8n.pt'))
    names = list(model.names.values())
    send({'ok': True, 'classes': names})
    while True:
        try:
            length = struct.unpack('!I', read_exact(sys.stdin.buffer, 4))[0]
            if not 0 < length < 16384:
                raise ValueError('Invalid inference request')
            request = json.loads(read_exact(sys.stdin.buffer, length))
            frame_length = struct.unpack('!I', read_exact(sys.stdin.buffer, 4))[0]
            if not 0 < frame_length <= 128*1024*1024:
                raise ValueError('Invalid frame size')
            frame = np.load(io.BytesIO(read_exact(sys.stdin.buffer, frame_length)), allow_pickle=False)
            if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
                raise ValueError('Expected an original BGR frame')
            if request['target_class'] not in names:
                raise ValueError('Target class is not available in this model')
            with contextlib.redirect_stdout(sys.stderr):
                # Match the old project's explicit CPU/imgsz416/conf.35 inference settings.
                # No capture resizing or frame skipping; Ultralytics handles its normal model preprocessing.
                result = model.predict(frame, device='cpu', imgsz=416, conf=.35, verbose=False)[0]
            objects = candidates_from_result(result, request['target_class'], (frame.shape[1], frame.shape[0]))
            markers = []
            calibration = request.get('camera_calibration')
            if calibration:
                markers = marker_observations(frame, ROOT / 'object_grasp/assets' / calibration,
                                              request['marker_size_mm'], request['camera'])
            send({'ok': True, 'candidates': objects, 'markers': markers})
        except EOFError:
            return
        except Exception as error:
            send({'ok': False, 'error': str(error)})


if __name__ == '__main__':
    main()
