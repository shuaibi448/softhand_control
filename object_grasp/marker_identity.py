"""Predict selected-object identity from recorded ArUco markers."""
from collections import Counter
from contextlib import ExitStack

import cv2

from .legacy_geometry import detect_markers, make_aruco_detector
from tools.score_grasp_recording import ROLES, open_recording, read_frame

SOURCE = 'Project16 ArUco 目标选区'
VERSION = '1.0'
DICTIONARY = 'DICT_4X4_50'


def valid_region(region, size):
    if (not isinstance(region, list) or len(region) != 4
            or not all(type(value) is int for value in region)):
        return False
    x1, y1, x2, y2 = region
    width, height = size
    return 0 <= x1 < x2 < width and 0 <= y1 < y2 < height


def marker_evidence(frame, selection, dictionary, detector):
    region = selection if isinstance(selection, list) else None
    evidence = dict(region=region, markers=[], marker_id=None)
    if region is None:
        return {**evidence, 'reason': 'unclear_target' if selection is None else 'no_selection'}
    if not valid_region(region, (frame.shape[1], frame.shape[0])):
        return {**evidence, 'reason': 'invalid_region'}

    x1, y1, x2, y2 = region
    corners, ids, _ = detect_markers(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), dictionary, detector)
    markers = evidence['markers']
    if ids is not None:
        for marker_id, polygon in zip(ids.ravel(), corners):
            points = polygon.reshape(4, 2)
            left, top = points.min(axis=0)
            right, bottom = points.max(axis=0)
            if x1 < left and y1 < top and right < x2 and bottom < y2:
                relation = 'inside'
            elif right < x1 or left > x2 or bottom < y1 or top > y2:
                relation = 'outside'
            else:
                relation = 'boundary'
            markers.append(dict(id=int(marker_id), corners=points.tolist(), relation=relation))
    candidates = [marker for marker in markers if marker['relation'] != 'outside']
    if not candidates:
        return {**evidence, 'reason': 'no_marker'}
    if len(candidates) > 1:
        return {**evidence, 'reason': 'multiple_markers'}
    candidate = candidates[0]
    if candidate['relation'] != 'inside':
        return {**evidence, 'reason': 'boundary_marker'}
    if Counter(marker['id'] for marker in markers)[candidate['id']] > 1:
        return {**evidence, 'reason': 'duplicate_id'}
    return {**evidence, 'marker_id': candidate['id'], 'reason': 'one_marker'}


def generate_predictions(recording, pairs, selections, paths, indices):
    """Read only the indexed original images and the separately saved selections."""
    dictionary, detector = make_aruco_detector(DICTIONARY)
    rows = []
    with ExitStack() as stack:
        readers = {role: open_recording(stack, paths[role], role) for role in ROLES}
        for palm, elbow in dict.fromkeys(pairs):
            selected = selections.get(f'{palm}:{elbow}', {})
            evidence = {}
            for role, number in zip(ROLES, (palm, elbow)):
                frame = read_frame(readers[role], role, indices[role][number])
                evidence[role] = marker_evidence(frame, selected.get(role, ''), dictionary, detector)
            palm_id, elbow_id = (evidence[role]['marker_id'] for role in ROLES)
            decision = None
            if palm_id is not None and elbow_id is not None:
                decision = 'same' if palm_id == elbow_id else 'different'
            rows.append(dict(palm_frame=palm, elbow_frame=elbow, decision=decision, evidence=evidence))
    return dict(recording=recording, source=SOURCE, version=VERSION, dictionary=DICTIONARY,
                opencv_version=cv2.__version__, predictions=rows)
