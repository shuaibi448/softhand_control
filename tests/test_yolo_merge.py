"""Detector integration and synthetic marker geometry; no camera or servo accessed."""
from types import SimpleNamespace
import time

import cv2
import numpy as np
import pytest

from object_grasp.app import Workbench
from object_grasp.yolo_worker import candidates_from_result, marker_observations
from object_grasp.yolo_bridge import validate_options


def test_yolo_boxes_filter_class_without_hiding_ambiguity():
    boxes = SimpleNamespace(xyxy=np.array([[10,20,50,80],[80,30,120,90],[0,0,15,15]]),
                            conf=np.array([.9,.8,.7]), cls=np.array([0,0,1]))
    result = SimpleNamespace(boxes=boxes, names={0:'bottle',1:'person'})
    objects = candidates_from_result(result,'bottle',(200,100))
    assert len(objects) == 2
    assert objects[0]['center'] == [30,50]
    assert objects[0]['confidence'] == .9
    assert objects[0]['detector'] == 'yolo'
    assert 'colour' not in objects[0]
    assert candidates_from_result(result,'cup',(200,100)) == []


@pytest.mark.parametrize('option', ['camera_calibration_camera0.npz','../camera_measured.npz','/tmp/old.npz'])
def test_old_trial_and_external_calibrations_are_never_selectable(option):
    with pytest.raises(ValueError):
        validate_options('yolo','bottle',option,50)


def test_missing_new_measured_calibration_is_not_replaced_with_estimated_intrinsics(tmp_path,monkeypatch):
    monkeypatch.setattr('object_grasp.yolo_bridge.ASSETS',tmp_path)
    with pytest.raises(ValueError,match='新实测'):
        validate_options('yolo','bottle','camera_measured.npz',50)
    assert validate_options('yolo','bottle','',None) is None
    (tmp_path/'camera_measured.npz').write_bytes(b'not-yet-a-real-calibration')
    for size in (None,0,-1,True,float('nan')):
        with pytest.raises(ValueError):
            validate_options('yolo','bottle','camera_measured.npz',size)


def synthetic_marker(tmp_path):
    frame = np.full((480,640,3),255,np.uint8)
    dictionary=cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    marker=cv2.aruco.generateImageMarker(dictionary,3,100)
    frame[190:290,270:370]=cv2.cvtColor(marker,cv2.COLOR_GRAY2BGR)
    path=tmp_path/'synthetic_only.npz'
    np.savez(path,camera_matrix=np.array([[800,0,320],[0,800,240],[0,0,1.]]),
             dist_coeffs=np.zeros(5),image_size=np.array([640,480]),camera_id=0)
    return frame,path


def test_aruco_camera_coordinates_have_correct_metric_scale(tmp_path):
    frame,path=synthetic_marker(tmp_path)
    markers=marker_observations(frame,path,50,0)
    assert len(markers)==1 and markers[0]['id']==3
    # The printed black square spans 100 px; subpixel refinement estimates its outer edges.
    assert markers[0]['camera_xyz_mm'][2] == pytest.approx(800*50/100,abs=1)
    assert abs(markers[0]['camera_xyz_mm'][0])<1
    assert markers[0]['frame']=='camera'
    assert markers[0]['object_association_verified'] is False


def test_aruco_rejects_wrong_resolution_and_physical_camera_metadata(tmp_path):
    frame,path=synthetic_marker(tmp_path)
    with pytest.raises(RuntimeError,match='分辨率'):
        marker_observations(frame[:240,:320],path,50,0)
    with pytest.raises(ValueError,match='camera 0'):
        marker_observations(frame,path,50,1)


def test_yolo_observations_use_workbench_freshness_and_ambiguity_guards():
    work=Workbench()
    work.running,work.source,work.detector=True,'camera','yolo'
    now=time.monotonic()
    candidate={'center':[80.,80.],'bbox':[50,50,60,60],'label':'bottle',
               'confidence':.92,'area_px':3600.,'detector':'yolo'}
    work._ingest(np.zeros((200,300,3),np.uint8),now,
                 {'candidates':[candidate,candidate.copy()],'markers':[]})
    state=work.snapshot()
    assert state['observation']['count']==2
    assert state['location'] is None and not work._agent_observation()['fresh']
    with pytest.raises(ValueError,match='未知'):
        work.action('run',{'scenario':'success'})
    work.frame_stamp=now-3
    assert work.snapshot()['markers']==[] and work.snapshot()['observation'] is None


def test_yolo_demo_mode_is_rejected_before_starting_any_camera():
    work=Workbench()
    with pytest.raises(ValueError,match='真实相机'):
        work.start('demo',detector='yolo')
    assert work.worker is None
