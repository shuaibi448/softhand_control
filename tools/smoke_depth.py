"""Smoke: DepthBridge round trip from the host environment; no camera or servo needed."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from object_grasp.depth_bridge import DepthBridge


def main():
    parser = argparse.ArgumentParser(description='Depth bridge smoke test')
    parser.add_argument('--image', help='可选真实图片 / Optional real image instead of a synthetic frame')
    parser.add_argument('--frames', type=int, default=2)
    args = parser.parse_args()

    if args.image:
        # cv2.imread cannot open non-ASCII paths on Windows.
        frame = cv2.imdecode(np.fromfile(args.image, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError(f'无法读取图片 / Cannot read image: {args.image}')
    else:
        frame = np.zeros((720, 1280, 3), np.uint8)
        for i in range(720):
            frame[i, :, :] = (i*255//720, 120, 255 - i*255//720)

    started = time.monotonic()
    bridge = DepthBridge()
    print(f'worker started in {time.monotonic()-started:.1f}s; model={bridge.info}')

    for i in range(max(1, args.frames)):
        result = bridge.depth(frame)
        depth = result['depth']
        assert np.isfinite(depth).all(), '非有限深度输出 / non-finite depth'
        print(f"frame {i}: {depth.shape} {depth.dtype} range "
              f"{float(depth.min()):.3f}..{float(depth.max()):.3f} in {result['elapsed_ms']} ms")
    bridge.close()
    print('SMOKE PASS')


if __name__ == '__main__':
    main()
