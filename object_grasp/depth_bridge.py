"""Keep torch dependencies in their existing environment, outside MediaPipe's runtime."""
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


class DepthBridge:
    def __init__(self, python=None, stop_event=None, encoder='vits', checkpoint=None):
        runtime = Path(python or os.environ.get('DEPTH_PYTHON')
                       or Path.home() / 'miniconda3/envs/yolov8_cap/python.exe')
        if not runtime.is_file():
            raise ValueError('找不到既有yolov8_cap环境；深度估计不可用 / Existing torch environment not found')
        folder = ROOT / 'logs/object_grasp/depth_runtime'
        folder.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(PYTHONDONTWRITEBYTECODE='1', TORCH_HOME=str(folder / 'torch'),
                   MPLCONFIGDIR=str(folder / 'matplotlib'), DEPTH_ENCODER=encoder)
        if checkpoint:
            env['DEPTH_CKPT'] = str(Path(checkpoint))
        self.queue = queue.Queue()
        self.log = (folder / ('worker_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.log')).open('xb')
        self.process = subprocess.Popen([str(runtime), '-B', '-X', 'utf8', '-m', 'object_grasp.depth_worker'],
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.closed = False
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.info = self._response(180, stop_event)[0]['model']
        except Exception:
            self.close()
            raise

    def _read(self):
        from .depth_worker import read_exact
        try:
            while True:
                size = struct.unpack('!I', read_exact(self.process.stdout, 4))[0]
                if not 0 < size <= 8*1024*1024:
                    raise ValueError('Invalid depth response')
                reply = json.loads(read_exact(self.process.stdout, size))
                payload_length = struct.unpack('!I', read_exact(self.process.stdout, 4))[0]
                payload = read_exact(self.process.stdout, payload_length) if payload_length else None
                self.queue.put((reply, payload))
        except Exception as error:
            self.queue.put(error)

    def _response(self, timeout, stop_event=None):
        deadline = time.monotonic()+timeout
        while True:
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError('深度加载已取消 / Depth loading cancelled')
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise RuntimeError('深度推理超时，请检查worker日志 / Depth timed out; inspect worker logs')
            try:
                reply = self.queue.get(timeout=min(.1, remaining))
                break
            except queue.Empty:
                continue
        if isinstance(reply, Exception):
            raise RuntimeError('深度进程已结束，请检查worker日志 / Depth worker stopped; inspect logs') from reply
        document, payload = reply
        if not document.get('ok'):
            raise ValueError(document.get('error', 'Depth inference failed'))
        return document, payload

    def depth(self, frame, input_size=518):
        if self.closed:
            raise RuntimeError('Depth worker closed')
        if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
            raise ValueError('期望原始BGR帧 / Expected an original BGR frame')
        request = json.dumps(dict(input_size=int(input_size))).encode('utf-8')
        buffer = io.BytesIO()
        np.save(buffer, frame, allow_pickle=False)
        data = buffer.getvalue()
        self.process.stdin.write(struct.pack('!I', len(request)) + request + struct.pack('!I', len(data)) + data)
        self.process.stdin.flush()
        document, payload = self._response(60)
        return {'depth': np.load(io.BytesIO(payload), allow_pickle=False),
                'elapsed_ms': document['elapsed_ms'], 'input_size': document['input_size'],
                'model': dict(self.info)}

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
