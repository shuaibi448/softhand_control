"""Isolated Depth Anything V2 CPU inference. Binary stdin frames, framed JSON stdout only.

Relative depth only (larger = closer); metric scale comes from measured points, not the model.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_CKPT = ROOT / 'downloads' / 'depth_anything_v2_vits.pth'
ENCODER_CONFIG = {
    'vits': (64, [48, 96, 192, 384]),
    'vitb': (128, [96, 192, 384, 768]),
    'vitl': (256, [256, 512, 1024, 1024]),
}


def read_exact(stream, length):
    parts = bytearray()
    while len(parts) < length:
        chunk = stream.read(length - len(parts))
        if not chunk:
            raise EOFError('Inference pipe closed')
        parts.extend(chunk)
    return bytes(parts)


def send(document, payload=b''):
    data = json.dumps(document, ensure_ascii=False, allow_nan=False).encode('utf-8')
    sys.stdout.buffer.write(struct.pack('!I', len(data)) + data + struct.pack('!I', len(payload)) + payload)
    sys.stdout.buffer.flush()


def load_model(ckpt, encoder):
    import torch
    if encoder not in ENCODER_CONFIG:
        raise ValueError('不支持的编码器 / Unsupported encoder: ' + encoder)
    if not ckpt.is_file():
        raise ValueError(f'权重文件不存在 / Checkpoint missing: {ckpt}')
    sys.path.insert(0, str(ROOT / 'vendor' / 'Depth-Anything-V2'))
    from depth_anything_v2.dpt import DepthAnythingV2
    features, out_channels = ENCODER_CONFIG[encoder]
    model = DepthAnythingV2(encoder=encoder, features=features, out_channels=out_channels)
    model.load_state_dict(torch.load(str(ckpt), map_location='cpu'))
    model.eval()
    return model


def main():
    import numpy as np
    ckpt = Path(os.environ.get('DEPTH_CKPT', '')) if os.environ.get('DEPTH_CKPT') else DEFAULT_CKPT
    encoder = os.environ.get('DEPTH_ENCODER', 'vits')
    with contextlib.redirect_stdout(sys.stderr):
        model = load_model(ckpt, encoder)
    send({'ok': True, 'model': {'encoder': encoder, 'checkpoint': ckpt.name,
                                'kind': 'relative_depth', 'larger_is_closer': True}})
    while True:
        try:
            length = struct.unpack('!I', read_exact(sys.stdin.buffer, 4))[0]
            if not 0 < length < 16384:
                raise ValueError('Invalid inference request')
            request = json.loads(read_exact(sys.stdin.buffer, length))
            frame_length = struct.unpack('!I', read_exact(sys.stdin.buffer, 4))[0]
            if not 0 < frame_length <= 128*1024*1024:
                raise ValueError('Invalid frame size')
            frame = np.load(io.BytesIO(read_exact(sys.stdin.buffer, frame_length)), allow_pickle=False)
            if frame.dtype != np.uint8 or frame.ndim != 3 or frame.shape[2] != 3:
                raise ValueError('Expected an original BGR frame')
            input_size = request.get('input_size', 518)
            if type(input_size) is not int or not 224 <= input_size <= 1036 or input_size % 14:
                raise ValueError('input_size 须为14的倍数且在224～1036之间 / input_size must be a multiple of 14 in 224..1036')
            with contextlib.redirect_stdout(sys.stderr):
                started = __import__('time').monotonic()
                # The vendored model expects RGB; capture frames here are BGR.
                depth = model.infer_image(frame[:, :, ::-1], input_size)
                elapsed = int((__import__('time').monotonic() - started) * 1000)
            if not np.isfinite(depth).all():
                raise ValueError('深度输出含非有限值 / Non-finite depth output')
            buffer = io.BytesIO()
            np.save(buffer, depth.astype(np.float32), allow_pickle=False)
            send({'ok': True, 'elapsed_ms': elapsed, 'input_size': input_size,
                  'shape': list(depth.shape)}, buffer.getvalue())
        except EOFError:
            return
        except Exception as error:
            send({'ok': False, 'error': str(error)})


if __name__ == '__main__':
    main()
