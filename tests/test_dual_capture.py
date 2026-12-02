"""Dual capture, native-frame recording and planning profiles; no real hardware."""
import json
import time

import cv2
import numpy as np
import pytest

from object_grasp.app import Workbench
from object_grasp.capabilities import HandCapabilities
from object_grasp.recording import FrameRecording
from object_grasp.dual import validate_stream_options


def wait_for(predicate, timeout=5):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        if predicate():return
        time.sleep(.02)
    raise AssertionError('Timed out waiting for dual capture')


@pytest.fixture
def camera_inputs(monkeypatch):
    original = cv2.VideoCapture
    class Capture:
        def isOpened(self): return True
        def get(self, prop): return 20.
        def set(self, prop, value): return True
        def read(self):
            time.sleep(.02)
            frame = np.zeros((80,100,3),np.uint8)
            frame[20:50,10:40,1] = 255
            frame[20:50,55:85,2] = 255
            return True, frame
        def release(self): pass
    monkeypatch.setattr(cv2,'VideoCapture', lambda src: Capture() if isinstance(src,int) else original(src))


def settings(source='camera'):
    return {role:{'source':source,'camera':index,'detector':'hsv'} for index,role in enumerate(('palm','elbow'))}


def test_four_fingers_six_channels_and_thumb_grouping(tmp_path):
    profile=HandCapabilities(tmp_path/'cap.json')
    assert profile.snapshot()['finger_count']==4
    assert profile.snapshot()['channel_count']==6
    profile.configure(['index','thumb'],'verified structure, not motion ranges')
    state=profile.snapshot()
    assert state['finger_count']==2 and state['channel_count']==4
    assert state['enabled_fingers']==['thumb','index']
    assert state['motion_limits_verified'] is False
    assert state['hardware_motion_available'] is False
    path=profile.save()
    profile.configure(['middle'])
    profile.save()
    assert HandCapabilities(path).snapshot()['channels']==['middle']
    assert len(list(tmp_path.glob('cap.json.bak-*')))==1


def test_profile_save_failure_does_not_publish_unsaved_capabilities(tmp_path,monkeypatch):
    profile=HandCapabilities(tmp_path/'cap.json')
    original=profile.snapshot()
    def fail():raise OSError('disk write failed')
    monkeypatch.setattr(profile,'save',fail)
    with pytest.raises(OSError):profile.configure_and_save(['thumb'],'not saved')
    assert profile.snapshot()==original


@pytest.mark.parametrize('fingers',[[],['little'],['thumb','thumb'],None,['thumb',True]])
def test_profile_rejects_unknown_duplicate_or_empty_fingers(tmp_path,fingers):
    profile=HandCapabilities(tmp_path/'cap.json')
    with pytest.raises(ValueError):profile.configure(fingers)
    assert profile.snapshot()['finger_count']==4


@pytest.mark.parametrize('options',[
    {'source':'camera','camera':True}, {'source':'camera','camera':-1},
    {'source':'camera','camera':None}, {'source':'network'},
    {'source':'demo','detector':'yolo'}, {'source':'video','video_path':'https://example.test/video.mp4'},
])
def test_bad_role_sources_are_rejected(options):
    with pytest.raises(ValueError):validate_stream_options(options)


def test_duplicate_camera_binding_rejected_before_stopping_single_preview(tmp_path,monkeypatch,camera_inputs):
    monkeypatch.setattr('object_grasp.app.ROOT',tmp_path)
    work=Workbench()
    try:
        work.start('camera',0)
        wait_for(lambda:work.snapshot()['frame_fresh'])
        invalid=settings('camera');invalid['elbow']['camera']=0
        with pytest.raises(ValueError,match='同一相机'):
            work.action('dual_start',{'streams':invalid})
        assert work.running is True
    finally:work.close()


def test_dual_role_identity_one_stop_and_single_dual_exclusion(tmp_path,monkeypatch,camera_inputs):
    monkeypatch.setattr('object_grasp.app.ROOT',tmp_path)
    work=Workbench()
    try:
        work.action('dual_start',{'streams':settings()})
        wait_for(lambda:work.snapshot()['dual']['pair']['both_fresh'])
        state=work.snapshot()
        assert state['running'] is False
        assert state['dual']['streams']['palm']['observation']['colour']=='green'
        assert state['dual']['streams']['elbow']['observation']['colour']=='red'
        assert state['dual']['pair']['hardware_synchronized'] is False
        assert state['dual']['pair']['spatially_fused'] is False
        work.action('dual_stop',{'role':'palm'})
        other=work.snapshot()['dual']['streams']['elbow']['sequence']
        wait_for(lambda:work.snapshot()['dual']['streams']['elbow']['sequence']>other)
        assert work.snapshot()['dual']['pair']['both_fresh'] is False
        assert work.snapshot()['dual']['streams']['palm']['observation'] is None
        with pytest.raises(ValueError,match='新鲜画面'):work.action('dual_record',{})
        work.start('camera',0)
        assert work.snapshot()['dual']['active'] is False
    finally:work.close()


def test_time_window_compares_actual_read_times_and_expires(monkeypatch,tmp_path):
    monkeypatch.setattr('object_grasp.app.ROOT',tmp_path)
    work=Workbench()
    monkeypatch.setattr('object_grasp.app.time.monotonic',lambda:100.4)
    for role,stamp in [('palm',100.),('elbow',100.3)]:
        stream=work.dual.streams[role]
        stream.running,stream.source=True,'demo'
        stream._ingest(np.zeros((80,100,3),np.uint8),stamp)
    pair=work.snapshot()['dual']['pair']
    assert pair['both_fresh'] is True and pair['delta_ms']==300
    assert pair['within_window'] is False
    monkeypatch.setattr('object_grasp.app.time.monotonic',lambda:102)
    assert work.snapshot()['dual']['pair']['delta_ms'] is None
    assert work.snapshot()['dual']['streams']['elbow']['observation'] is None
    work.close()


def test_lossless_recording_preserves_pixels_and_per_frame_index(tmp_path):
    recorder=FrameRecording(tmp_path/'palm','demo',20)
    rng=np.random.default_rng(7)
    frames=[rng.integers(0,256,(48,64,3),dtype=np.uint8) for _ in range(4)]
    for i,frame in enumerate(frames):recorder.write(frame,10+i*.07,'test-wall',i+20,5)
    recorder.close()
    rows=[json.loads(line) for line in (tmp_path/'palm/frames.jsonl').read_text().splitlines()]
    assert [row['sequence'] for row in rows]==[20,21,22,23]
    assert rows[1]['received_monotonic']==pytest.approx(10.07)
    assert rows[0]['hardware_exposure_timestamp'] is False
    cap=cv2.VideoCapture(str(tmp_path/'palm/frames.avi'))
    try:
        for original in frames:
            ok,decoded=cap.read()
            assert ok
            np.testing.assert_array_equal(decoded,original)
        assert cap.read()[0] is False
    finally:cap.release()


@pytest.mark.parametrize('failure', ['frames.jsonl', 'recording.json'])
def test_dual_stop_retries_failed_finalization(tmp_path, monkeypatch, failure):
    from pathlib import Path
    from unittest.mock import Mock
    monkeypatch.setattr('object_grasp.app.ROOT', tmp_path)
    work = Workbench()
    palm, elbow = (work.dual.streams[r] for r in ('palm', 'elbow'))
    palm.recorder = FrameRecording(tmp_path/'palm', 'camera', 20)
    elbow.recorder = FrameRecording(tmp_path/'elbow', 'camera', 20)
    index = palm.recorder.index
    try:
        with monkeypatch.context() as patch:
            if failure == 'frames.jsonl':
                patch.setattr(palm.recorder, 'index', Mock(wraps=index, close=Mock(side_effect=OSError('disk'))))
            else:
                original = json.dump
                def fail_report(report, stream, **kwargs):
                    if Path(stream.name).parent == tmp_path/'palm':
                        stream.write('{')
                        raise OSError('disk')
                    return original(report, stream, **kwargs)
                patch.setattr(json, 'dump', fail_report)
            for _ in range(2):
                with pytest.raises(OSError, match=r'palm.*' + failure):
                    work.action('dual_record_stop', {})
            with pytest.raises(OSError, match=failure):
                palm.stop_recording('source_ended')
            assert not palm.recorder.active
            assert palm.recorder.snapshot()['finalize_pending']
            assert not (tmp_path/'palm/recording.json').exists()
            assert (tmp_path/'elbow/recording.json').is_file()
        work.action('dual_record_stop', {})
        work.action('dual_record_stop', {})
        report = json.loads((tmp_path/'palm/recording.json').read_text(encoding='utf8'))
        assert report['stop_reason'] == 'user_stopped'
        if failure == 'frames.jsonl':
            assert 'frames.jsonl' in report['error']
        else:
            assert not report['error']
        assert not palm.recorder.snapshot()['finalize_pending']
    finally:
        work.close()


def test_recording_refuses_dimension_changes_and_odd_frame_cropping(tmp_path):
    recorder=FrameRecording(tmp_path/'first','camera',0)
    recorder.write(np.zeros((40,60,3),np.uint8),1,'test',1,1)
    recorder.write(np.zeros((42,60,3),np.uint8),2,'test',2,1)
    assert recorder.snapshot()['frames']==1 and recorder.active is False
    assert '尺寸改变' in recorder.error
    odd=FrameRecording(tmp_path/'odd','demo',20)
    odd.write(np.zeros((41,61,3),np.uint8),1,'test',1,1)
    assert odd.active is False and odd.count==0 and '奇数' in odd.error


def test_dual_records_replay_and_scrubbed_session_snapshot(tmp_path,monkeypatch,camera_inputs):
    monkeypatch.setattr('object_grasp.app.ROOT',tmp_path)
    work=Workbench()
    try:
        work.action('dual_start',{'streams':settings()})
        wait_for(lambda:work.snapshot()['dual']['pair']['both_fresh'])
        folder=work.action('dual_record',{})['path']
        wait_for(lambda:all(s['recording'] and s['recording']['frames']>=4 for s in work.snapshot()['dual']['streams'].values()))
        work.action('dual_record_stop',{})
        from pathlib import Path
        folder=Path(folder)
        manifest=json.loads((folder/'session.json').read_text(encoding='utf-8'))
        assert manifest['capabilities']['finger_count']==4
        assert (folder/'palm/recording.json').is_file() and (folder/'elbow/frames.avi').is_file()
        saved=work.action('save_record',{})['path']
        record=json.loads(Path(saved).read_text(encoding='utf-8'))
        assert 'token' not in record and 'jpeg' not in record
        assert all('token' not in s and 'jpeg' not in s for s in record['dual']['streams'].values())
        replay=settings()
        replay['palm'].update(source='video',video_path=str(folder/'palm/frames.avi'))
        work.action('dual_start',{'streams':replay})
        wait_for(lambda:work.snapshot()['dual']['streams']['palm']['source']=='video' and work.snapshot()['dual']['streams']['palm']['sequence']>4)
        wait_for(lambda:not work.snapshot()['dual']['streams']['palm']['running'])
        assert work.snapshot()['dual']['streams']['palm']['observation'] is None
        assert work.snapshot()['dual']['streams']['elbow']['running'] is True
    finally:work.close()


def test_camera_failure_is_local_to_its_role(tmp_path,monkeypatch,camera_inputs):
    monkeypatch.setattr('object_grasp.app.ROOT',tmp_path)
    opened=[]
    class FailedCapture:
        def __init__(self,index):opened.append(index)
        def isOpened(self):return False
        def release(self):pass
    working = cv2.VideoCapture
    monkeypatch.setattr(cv2,'VideoCapture',lambda src: FailedCapture(src) if src == 2 else working(src))
    work=Workbench()
    try:
        config=settings();config['palm'].update(source='camera',camera=2)
        work.action('dual_start',{'streams':config})
        wait_for(lambda:bool(work.snapshot()['dual']['streams']['palm']['error']))
        wait_for(lambda:work.snapshot()['dual']['streams']['elbow']['frame_fresh'])
        assert opened==[2]
        assert work.snapshot()['dual']['streams']['palm']['jpeg'] is None
        assert work.snapshot()['dual']['pair']['within_window'] is False
    finally:work.close()
