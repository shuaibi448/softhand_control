"""Keep YOLO dependencies in their existing environment, outside MediaPipe's runtime."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import queue
import struct
import subprocess
import threading
import time
from datetime import datetime

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'object_grasp/assets'


def validate_options(detector, target_class, calibration, marker_size):
    if detector not in ('hsv', 'yolo'):
        raise ValueError('请选择颜色或YOLO检测 / Invalid detector')
    if not isinstance(target_class, str) or not 0 < len(target_class) <= 80:
        raise ValueError('请填写模型类别名称 / Enter a model class name')
    if calibration not in ('', 'camera_measured.npz'):
        raise ValueError('无效标定文件选项 / Invalid calibration choice')
    if calibration:
        if not (ASSETS / calibration).is_file():
            raise ValueError('尚无新实测标定文件；旧试验标定已排除 / New measured calibration is missing; old trial calibration excluded')
        if detector != 'yolo':
            raise ValueError('ArUco几何请使用YOLO模式 / Choose YOLO mode for marker geometry')
        from .core import finite_number
        size = finite_number(marker_size, '标记实测边长')
        if size <= 0:
            raise ValueError('请填写标记黑框的实测正数边长 / Enter a positive measured marker size')
        return size
    return None


class YoloBridge:
    def __init__(self, python=None, stop_event=None):
        runtime = Path(python) if python else Path.home() / 'miniconda3/envs/yolov8_cap/python.exe'
        if not runtime.is_file():
            raise ValueError('找不到既有yolov8_cap环境；颜色模式仍可用 / Existing YOLO environment not found')
        folder = ROOT / 'logs/object_grasp/yolo_runtime'
        folder.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        # The user's existing YOLO runtime has required packages in its user site.
        # Enable those only in this worker; the MediaPipe host retains -s isolation.
        env.pop('PYTHONNOUSERSITE', None)
        env.update(PYTHONDONTWRITEBYTECODE='1', YOLO_CONFIG_DIR=str(folder / 'settings'),
                   MPLCONFIGDIR=str(folder / 'matplotlib'), TORCH_HOME=str(folder / 'torch'))
        self.queue = queue.Queue()
        self.log = (folder / ('worker_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.log')).open('xb')
        self.process = subprocess.Popen([str(runtime), '-B', '-X', 'utf8', '-m', 'object_grasp.yolo_worker'],
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.closed = False
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.classes = self._response(45, stop_event)['classes']
        except Exception:
            self.close()
            raise

    def _read(self):
        from .yolo_worker import read_exact
        try:
            while True:
                size = struct.unpack('!I', read_exact(self.process.stdout, 4))[0]
                if not 0 < size <= 8*1024*1024:
                    raise ValueError('Invalid YOLO response')
                self.queue.put(json.loads(read_exact(self.process.stdout, size)))
        except Exception as error:
            self.queue.put(error)

    def _response(self, timeout, stop_event=None):
        deadline = time.monotonic()+timeout
        while True:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError('YOLO loading cancelled')
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise RuntimeError('YOLO推理超时，请检查worker日志 / YOLO timed out; inspect worker logs')
            try:
                reply = self.queue.get(timeout=min(.1, remaining))
                break
            except queue.Empty:
                continue
        if isinstance(reply, Exception):
            raise RuntimeError('YOLO进程已结束，请检查worker日志 / YOLO worker stopped; inspect logs') from reply
        if not reply.get('ok'):
            raise ValueError(reply.get('error', 'YOLO inference failed'))
        return reply

    def detect(self, frame, target_class, camera=0, calibration='', marker_size=None):
        if self.closed:
            raise RuntimeError('YOLO worker closed')
        request = json.dumps(dict(target_class=target_class, camera=camera,
                                  camera_calibration=calibration, marker_size_mm=marker_size)).encode('utf-8')
        buffer = io.BytesIO()
        np.save(buffer, frame, allow_pickle=False)
        data = buffer.getvalue()
        self.process.stdin.write(struct.pack('!I', len(request)) + request + struct.pack('!I', len(data)) + data)
        self.process.stdin.flush()
        return self._response(15)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        for stream in (self.process.stdin, self.process.stdout):
            stream.close()
        self.log.close()
