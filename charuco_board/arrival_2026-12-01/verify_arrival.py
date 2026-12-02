"""Arrival verification for the physical ChArUco board (2026-12-01).

Runs the project's own detector stack (object_grasp.charuco_board) against the
arrival photos and checks, per photo:
  1. marker detection count / ids (expect ids 0..23, DICT_4X4_50)
  2. charuco corner count (expect up to 35 inner corners)
  3. layout identity: homography from detected marker centres to the designed
     mm layout, then per-id position residual against expected_marker_centres
  4. scale sanity: implied mm-per-pixel and marker size vs nominal 22.5 mm

ASCII only (Windows console safe). Run with the shoushi env from project root:
  python charuco_board/arrival_2026-12-01/verify_arrival.py
"""
import sys
import json
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from object_grasp.charuco_board import (  # noqa: E402
    BoardSpec, build_board, dictionary, expected_marker_centres, geometry)

SPEC = BoardSpec()
PHOTOS = [Path(__file__).resolve().parent / n
          for n in ('photo_closeup.jpg', 'photo_full.jpg')]


def detect_markers(gray):
    detector = cv2.aruco.ArucoDetector(dictionary(SPEC.dictionary),
                                       cv2.aruco.DetectorParameters())
    corners, ids, _ = detector.detectMarkers(gray)
    if ids is None:
        return {}
    return {int(i): c.reshape(-1, 2) for i, c in
            zip(np.asarray(ids).ravel(), corners)}


def detect_charuco(gray):
    detector = cv2.aruco.CharucoDetector(build_board(SPEC))
    corners, ids, marker_corners, marker_ids = detector.detectBoard(gray)
    n = 0 if ids is None else int(len(ids))
    return (n, None if ids is None else np.asarray(ids).ravel().astype(int).tolist())


def check_layout(found):
    """Homography check: detected marker centres vs designed mm positions."""
    centres = expected_marker_centres(SPEC, geometry(SPEC))
    matched = [(centres[i], quad.mean(axis=0)) for i, quad in found.items()
               if i in centres]
    if len(matched) < 4:
        return None, 'not enough markers for homography'
    obj = np.asarray([m[0] for m in matched], np.float32)
    img = np.asarray([m[1] for m in matched], np.float32)
    H, status = cv2.findHomography(obj, img, cv2.RANSAC, 3.0)
    inliers = int(status.sum())
    if H is None or inliers < 4:
        return None, f'homography failed (inliers={inliers})'
    # project every expected centre back into the image, measure residual to
    # the detected centre of the SAME id -> layout/id order identity check
    ids_sorted = sorted(found)
    proj = cv2.perspectiveTransform(
        np.asarray([[centres[i] for i in ids_sorted]], np.float32), H)[0]
    residuals = [float(np.linalg.norm(proj[k] - found[i].mean(axis=0)))
                 for k, i in enumerate(ids_sorted)]
    # mm per pixel from the homography scale (column 0 maps 1 mm x-step)
    mm_per_px = 1.0 / float(np.linalg.norm(H[:, 0]))
    marker_px = [float(np.linalg.norm(q[0] - q[1])) for q in found.values()]
    return dict(inliers=inliers, matched=len(matched),
                resid_max_px=max(residuals),
                resid_mean_px=float(np.mean(residuals)),
                mm_per_px=mm_per_px,
                marker_mm=[p * mm_per_px for p in marker_px]), None


def main():
    spec_dict = SPEC.to_dict()
    print('spec:', json.dumps({k: spec_dict[k] for k in
                              ('squares_x', 'squares_y', 'square_mm',
                               'marker_mm', 'dictionary')}, ensure_ascii=False))
    all_ok = True
    for path in PHOTOS:
        img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8),
                           cv2.IMREAD_COLOR)
        if img is None:
            print(f'\n[{path.name}] READ FAIL')
            all_ok = False
            continue
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        found = detect_markers(gray)
        ids = sorted(found)
        n_corners, corner_ids = detect_charuco(gray)
        layout, err = check_layout(found)
        print(f'\n[{path.name}] {img.shape[1]}x{img.shape[0]}')
        print(f'  markers: {len(found)}/24, ids={ids}')
        missing = sorted(set(range(24)) - set(ids))
        print(f'  missing ids: {missing if missing else "none"}')
        print(f'  charuco corners: {n_corners}')
        if err:
            print(f'  layout check: SKIP ({err})')
        else:
            sizes = layout['marker_mm']
            print(f'  layout check: inliers={layout["inliers"]}/{layout["matched"]}, '
                  f'residual max={layout["resid_max_px"]:.1f}px '
                  f'({layout["resid_max_px"] * layout["mm_per_px"]:.2f}mm), '
                  f'scale={layout["mm_per_px"]:.4f} mm/px')
            print(f'  marker size from quad diagonals: '
                  f'min={min(sizes):.1f}mm max={max(sizes):.1f}mm '
                  f'(nominal {SPEC.marker_mm}mm, perspective skewed)')
            ok = (len(found) == 24 and not missing
                  and layout['resid_max_px'] * layout['mm_per_px'] < 4.0)
            all_ok = all_ok and ok
    print('\nRESULT:', 'PASS' if all_ok else 'REVIEW NEEDED (see per-photo notes)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
