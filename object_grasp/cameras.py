"""Cancellable camera discovery. No probing until an explicit user action."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from .actions.machine import _atomic_write
from .framerate import validate_fps
from .resolution import validate_resolution


class CameraPreferences:
    """Operator-assigned physical roles and capture modes on this PC."""
    def __init__(self, path):
        self.path = path
        self.settings = {'role': None, 'bindings': {}}
        self.error = ''
        if path.is_file():
            try:
                self.settings = self._validate(json.loads(path.read_text(encoding='utf-8')))
            except (ValueError, TypeError, AttributeError, OSError) as exc:
                self.error = f'相机偏好读取失败，请重新选择并绑定设备。{exc}'

    @staticmethod
    def _validate(settings):
        role = settings.get('role')
        bindings = {}
        if role not in (None, 'palm', 'elbow'):
            raise ValueError('请选择手心或手肘相机')
        for name, data in settings.get('bindings', {}).items():
            index = data.get('camera')
            if name not in ('palm', 'elbow') or type(index) is not int or not 0 <= index <= 32:
                raise ValueError('请为手心或手肘选择 0～32 的设备编号')
            if any(item['camera'] == index for item in bindings.values()):
                raise ValueError('手心和手肘不能绑定同一个设备编号，请先解除原绑定')
            bindings[name] = dict(camera=index, resolution=validate_resolution(data.get('resolution', '')),
                                  fps=validate_fps(data.get('fps', 0)))
        return dict(role=role, bindings=bindings)

    def save(self, role, *, binding_role=None, binding=None):
        bindings = dict(self.settings['bindings'])
        if binding_role is not None:
            if binding_role not in ('palm', 'elbow'):
                raise ValueError('请选择需要绑定的相机角色')
            if binding is None:
                bindings.pop(binding_role, None)
            elif isinstance(binding, dict):
                bindings[binding_role] = binding
            else:
                raise ValueError('相机绑定无效')
        settings = self._validate(dict(role=role, bindings=bindings))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, settings)
        self.settings = settings
        self.error = ''


def probe_camera(index, cancel):
    if cancel.is_set(): return None
    command = [sys.executable, '-s', '-X', 'utf8', '-B', '-m', 'object_grasp.camera_probe', str(index)]
    with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0) as process:
        # Include Python/OpenCV startup and the USB driver's first-frame warm-up.
        # Keep cancellation responsive while bounding a hung open/read operation.
        for _ in range(120):
            try:
                output, _ = process.communicate(timeout=.1)
                if process.returncode: return None
                return json.loads(output.decode('utf-8'))
            except subprocess.TimeoutExpired:
                if cancel.is_set(): break
        process.kill()
        process.communicate()
        return None


class CameraDiscovery:
    def __init__(self, probe=probe_camera):
        self.probe = probe
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.thread = None
        self.running = False
        self.closed = False
        self.devices = []
        self.checked = 0
        self.total = 0
        self.error = ''

    def start(self, max_index=3):
        if type(max_index) is not int or not 0 <= max_index <= 32:
            raise ValueError('检测范围须为0～32的整数')
        with self.lock:
            if self.closed: raise ValueError('工作台已关闭')
            if self.thread and self.thread.is_alive(): raise ValueError('正在检测相机，请等待或取消')
            self.cancel = threading.Event()
            self.running = True
            self.devices, self.checked, self.total, self.error = [], 0, max_index+1, ''
            self.thread = threading.Thread(target=self._scan, args=(max_index,), daemon=True)
            self.thread.start()

    def _scan(self, max_index):
        try:
            for index in range(max_index+1):
                if self.cancel.is_set(): break
                result = self.probe(index, self.cancel)
                with self.lock:
                    if self.cancel.is_set(): break
                    if result: self.devices.append(result)
                    self.checked += 1
        except Exception:
            with self.lock: self.error = '相机检测失败，请检查驱动、隐私权限或其他程序占用情况'
        finally:
            with self.lock: self.running = False

    def stop(self):
        self.cancel.set()

    def snapshot(self):
        with self.lock:
            return dict(running=self.running, devices=copy.deepcopy(self.devices), checked=self.checked,
                        total=self.total, cancelled=self.cancel.is_set(), error=self.error)

    def close(self):
        with self.lock: self.closed = True
        self.stop()
        if self.thread: self.thread.join(timeout=4)
