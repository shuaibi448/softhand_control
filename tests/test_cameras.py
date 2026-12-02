"""Discovery state and acquisition exclusion; no physical device access."""
import threading
import pytest

from object_grasp.app import Workbench
from object_grasp.cameras import CameraDiscovery, probe_camera


def test_discovery_is_opt_in_and_collects_indices():
    calls = []
    def probe(index, cancel):
        calls.append(index)
        return dict(index=index, width=640, height=480, preview='test') if index in (0, 2) else None
    cameras = CameraDiscovery(probe)
    assert not calls and cameras.snapshot()['devices'] == []
    cameras.start(3)
    cameras.thread.join(2)
    result = cameras.snapshot()
    assert calls == [0, 1, 2, 3]
    assert [d['index'] for d in result['devices']] == [0, 2]
    assert not result['running'] and result['checked'] == result['total'] == 4
    result['devices'].clear()
    assert len(cameras.snapshot()['devices']) == 2
    cameras.close()


def test_cancel_and_duplicate_scan_and_close():
    entered = threading.Event()
    def probe(index, cancel):
        entered.set()
        cancel.wait(2)
        return dict(index=index)
    cameras = CameraDiscovery(probe)
    cameras.start(9)
    assert entered.wait(1)
    with pytest.raises(ValueError): cameras.start()
    cameras.close()
    state = cameras.snapshot()
    assert state['cancelled'] and not state['running'] and state['devices'] == []
    with pytest.raises(ValueError): cameras.start()


@pytest.mark.parametrize('value', [-1, 33, 1.5, True, None])
def test_invalid_scan_range(value):
    with pytest.raises(ValueError): CameraDiscovery().start(value)


def test_active_stream_not_stopped_by_scan():
    bench = Workbench()
    try:
        child = bench.dual.streams['palm']
        child.source, child.running = 'camera', True
        with pytest.raises(ValueError, match='先停止'): bench.action('cameras_scan', {})
        assert child.running and not bench.cameras.running
    finally: bench.close()


def test_scan_blocks_camera_acquisition_without_stopping_demo():
    bench = Workbench()
    try:
        bench.cameras.running = True
        with pytest.raises(ValueError, match='检测尚未结束'): bench.start('camera', 0)
        settings = {role:dict(source='camera',camera=index) for index,role in enumerate(('palm','elbow'))}
        with pytest.raises(ValueError, match='检测尚未结束'): bench.action('dual_start', dict(streams=settings))
        assert not bench.running and not any(s.running for s in bench.dual.streams.values())
    finally:
        bench.cameras.running = False
        bench.close()


def test_driver_timeout_kills_probe_and_suppresses_console(monkeypatch):
    import subprocess
    from object_grasp import cameras
    class Process:
        returncode = None
        killed = False
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def communicate(self, timeout=None):
            if not self.killed: raise subprocess.TimeoutExpired('probe', timeout)
            return b'', b''
        def kill(self): self.killed = True
    process = Process()
    monkeypatch.setattr(cameras.subprocess, 'Popen', lambda *a,**k: process)
    assert probe_camera(0, threading.Event()) is None and process.killed


def test_slow_first_frame_is_not_discarded_after_three_seconds(monkeypatch):
    import subprocess
    from object_grasp import cameras
    class Process:
        returncode = 0
        polls = 0
        killed = False
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def communicate(self, timeout=None):
            self.polls += 1
            if self.killed: return b'', b''
            if self.polls < 40: raise subprocess.TimeoutExpired('probe', timeout)
            return b'{"index": 0, "width": 640, "height": 480}', b''
        def kill(self): self.killed = True
    process = Process()
    monkeypatch.setattr(cameras.subprocess, 'Popen', lambda *a,**k: process)
    assert probe_camera(0, threading.Event())['index'] == 0
    assert not process.killed
