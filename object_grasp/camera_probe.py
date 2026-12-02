"""Isolated opt-in camera probe; parent bounds driver open/read time."""
import base64
import json
import sys

import cv2


def probe(index):
    capture = cv2.VideoCapture(index)
    try:
        if not capture.isOpened(): return None
        ok, frame = capture.read()
        if not ok or frame is None: return None
        height, width = frame.shape[:2]
        preview = cv2.resize(frame, (240, max(1, round(height*240/width))))
        ok, encoded = cv2.imencode('.jpg', preview)
        if not ok: return None
        return dict(index=index, width=width, height=height,
                    preview=base64.b64encode(encoded).decode('ascii'))
    finally:
        capture.release()


if __name__ == '__main__':
    print(json.dumps(probe(int(sys.argv[1]))), flush=True)
