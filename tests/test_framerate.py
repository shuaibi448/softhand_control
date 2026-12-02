"""Driver hints, measured receipt rate and preview independence; no devices."""
import threading
import time
from urllib.error import HTTPError
from urllib.request import urlopen

import cv2
import numpy as np
import pytest

from object_grasp.app import Workbench, make_server
from object_grasp.dual import validate_stream_options
from object_grasp.framerate import validate_fps


@pytest.mark.parametrize('value',[0,1,15,29.97,30,60,120])
def test_valid_fps(value):
    assert validate_fps(value)==value


@pytest.mark.parametrize('value',[-1,.5,121,None,True,'30',float('nan'),float('inf')])
def test_invalid_fps(value):
    with pytest.raises(ValueError):validate_fps(value)


def test_driver_hint_separate_from_reported_and_measured_fps(monkeypatch):
    from object_grasp import app
    settings=[]
    class Capture:
        def __init__(self,*args):pass
        def isOpened(self):return True
        def set(self,key,value):settings.append((key,value));return True
        def get(self,key):return 24.
        def read(self):time.sleep(.025);return True,np.full((120,160,3),100,np.uint8)
        def release(self):pass
    monkeypatch.setattr(app.cv2,'VideoCapture',Capture)
    bench=Workbench(enable_modules=False)
    try:
        bench.action('start',dict(source='camera',camera=0,fps=60))
        end=time.monotonic()+3
        while time.monotonic()<end and bench.sequence<5:time.sleep(.01)
        snapshot=bench.snapshot()
        assert (cv2.CAP_PROP_FPS,60) in settings
        assert snapshot['requested_fps']==60 and snapshot['driver_fps']==24
        assert 0<snapshot['capture_fps']<60
        before=bench.epoch
        with pytest.raises(ValueError):bench.start('camera',fps=121)
        assert bench.epoch==before
    finally:bench.close()


def test_measured_rate_and_stopped_rate(monkeypatch):
    from object_grasp import app
    bench=Workbench(enable_modules=False)
    frame=np.zeros((120,160,3),np.uint8)
    bench.running=True
    try:
        for timestamp in (10.,10.1,10.2):bench._ingest(frame.copy(),timestamp)
        monkeypatch.setattr(app.time,'monotonic',lambda:10.2)
        assert bench.snapshot()['capture_fps']==10.
        bench.halt()
        assert bench.snapshot()['capture_fps']==0
    finally:bench.close()


def test_dual_rate_validation():
    assert validate_stream_options(dict(source='camera',camera=0,fps=60))['fps']==60
    with pytest.raises(ValueError):validate_stream_options(dict(source='camera',camera=0,fps=-1))


def test_raw_preview_does_not_wait_for_chessboard_lock():
    bench=Workbench()
    bench.source='camera';bench.camera=0;bench.running=True
    frame=np.full((720,1280,3),120,np.uint8)
    bench._ingest(frame.copy(),time.monotonic())
    server=make_server(bench)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url=f'http://127.0.0.1:{server.server_port}/api/intrinsics/frame'
    try:
        with bench.intrinsics.lock:
            with urlopen(url+'?role=single',timeout=.7) as response:
                assert response.headers['X-Frame-Sequence']==str(bench.sequence)
                actual=cv2.imdecode(np.frombuffer(response.read(),np.uint8),cv2.IMREAD_COLOR)
                assert actual.shape==frame.shape
        with pytest.raises(HTTPError) as error:urlopen(url+'?role=invalid',timeout=1)
        assert error.value.code==409
        bench.halt()
        with pytest.raises(HTTPError) as error:urlopen(url+'?role=single',timeout=1)
        assert error.value.code==409
    finally:server.shutdown();server.server_close();bench.close();thread.join(2)
