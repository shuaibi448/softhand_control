"""Requested/actual resolution and pre-collection preview regressions."""
import time
import cv2
import numpy as np
import pytest

from object_grasp.app import Workbench
from object_grasp.dual import validate_stream_options
from object_grasp.intrinsics import Intrinsics
from object_grasp.resolution import request_resolution, verify_resolution, validate_resolution


@pytest.mark.parametrize('value', ['1280x720','1920x1080','640x480','2560x1440','3280x2464','3840x2160',''])
def test_allowed_resolution(value):
    assert validate_resolution(value)==value


@pytest.mark.parametrize('value', ['1280x0','banana',None,33])
def test_bad_resolution(value):
    with pytest.raises(ValueError): validate_resolution(value)


def test_driver_request_and_verification():
    values=[]
    class Capture:
        def set(self,key,value):values.append((key,value));return False
    request_resolution(Capture(),'1280x720')
    assert values==[(cv2.CAP_PROP_FRAME_WIDTH,1280),(cv2.CAP_PROP_FRAME_HEIGHT,720)]
    assert verify_resolution(np.zeros((720,1280,3),np.uint8),'1280x720')=='1280x720'
    with pytest.raises(ValueError,match='实际输出 640x480'):
        verify_resolution(np.zeros((480,640,3),np.uint8),'1280x720')


def test_dual_resolution_validated_before_source_changes():
    options=validate_stream_options(dict(source='camera',camera=1,resolution='1280x960'))
    assert options['resolution']=='1280x960'
    with pytest.raises(ValueError):validate_stream_options(dict(source='camera',camera=1,resolution='bad'))


def test_collection_preview_before_create_and_actual_resolution_binding(tmp_path):
    frame=np.full((720,1280,3),100,np.uint8)
    def source(role):return frame.copy(),dict(camera=1,epoch=0,received_monotonic=time.monotonic())
    session=Intrinsics(tmp_path,source)
    state=session.snapshot(live=True,preview_role='single')
    assert state['session'] is None and state['source_preview']['image_size']==[1280,720]
    assert state['source_preview']['jpeg']
    # Placeholder-like zeros must fail clearly, without creating a session.
    with pytest.raises(ValueError):session.create(dict(role='single',cols=0,rows=0,square_mm=0,camera_label='camera 1'))
    assert session.doc is None
    session.create(dict(role='single',cols=6,rows=5,square_mm=25,camera_label='camera 1'))
    assert session.doc['camera_id']==1 and session.doc['image_size']==[1280,720]


def test_changed_resolution_keeps_full_preview_but_blocks_old_collection(tmp_path):
    frame=np.full((480,640,3),100,np.uint8)
    def source(role):return frame.copy(),dict(camera=1,epoch=0,received_monotonic=time.monotonic())
    session=Intrinsics(tmp_path,source)
    session.create(dict(role='single',cols=9,rows=7,square_mm=30,camera_label='camera 1'))
    frame=np.full((1080,1920,3),100,np.uint8)
    state=session.snapshot(live=True,preview_role='single')
    assert state['live'] is None
    assert state['source_preview']['image_size']==[1920,1080]
    assert '分辨率改变' in state['error']
    with pytest.raises(ValueError,match='分辨率改变'):session.capture()
    assert session.doc['samples']==[]


def test_photo_board_9_by_7_corners_and_30mm_native_capture(tmp_path,monkeypatch):
    frame=np.full((960,1280,3),180,np.uint8)
    for row in range(8):
        for col in range(10):
            frame[160+row*80:160+(row+1)*80,240+col*80:240+(col+1)*80]=255*((row+col)%2)
    # Exercise the SB fallback used by the supplied borderless paper-board photo.
    monkeypatch.setattr(cv2,'findChessboardCorners',lambda *args,**kwargs:(False,None))
    def source(role):return frame.copy(),dict(camera=1,epoch=0,received_monotonic=time.monotonic())
    session=Intrinsics(tmp_path,source)
    session.create(dict(role='single',cols=9,rows=7,square_mm=30,camera_label='30mm board'))
    state=session.snapshot(live=True,preview_role='single')
    assert state['live']['quality']['found']
    assert len(state['live']['quality']['corners'])==63
    session.capture()
    assert session.doc['square_mm']==30 and session.doc['image_size']==[1280,960]
    pngs=list(session.folder.glob('*.png'))
    assert len(pngs)==1
    # cv2.imread cannot open non-ASCII paths on Windows; decode from bytes instead.
    saved=cv2.imdecode(np.fromfile(pngs[0],np.uint8),cv2.IMREAD_COLOR)
    np.testing.assert_array_equal(saved,frame)


@pytest.mark.parametrize('requested,actual,success', [('1280x720',(1280,720),True),('1280x720',(640,480),False)])
def test_worker_checks_real_frames_without_resizing(monkeypatch,requested,actual,success):
    from object_grasp import app
    settings=[]
    class Capture:
        def __init__(self,*args):pass
        def isOpened(self):return True
        def set(self,key,value):settings.append((key,value));return True
        def get(self,key):return 30.
        def read(self):time.sleep(.005);return True,np.full((actual[1],actual[0],3),117,np.uint8)
        def release(self):pass
    monkeypatch.setattr(app.cv2,'VideoCapture',Capture)
    bench=Workbench()
    try:
        bench.action('start',dict(source='camera',camera=1,resolution=requested))
        end=time.monotonic()+3
        while time.monotonic()<end:
            snapshot=bench.snapshot()
            if snapshot['frame_fresh'] or snapshot['error']:break
            time.sleep(.01)
        assert snapshot['requested_resolution']==requested and snapshot['actual_camera_size']==list(actual)
        if success:
            assert snapshot['image_size']==list(actual)
            np.testing.assert_array_equal(bench.frame,np.full((720,1280,3),117,np.uint8))
        else:
            assert not snapshot['frame_fresh'] and snapshot['jpeg'] is None
            assert '实际输出 640x480' in snapshot['error']
    finally:bench.close()
