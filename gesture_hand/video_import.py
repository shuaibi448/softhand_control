"""Receive a browser-selected video into the local application's logs folder."""
from pathlib import Path
import uuid

import cv2

MAX_VIDEO_BYTES = 512 * 1024 * 1024
VIDEO_EXTENSIONS = (".mp4", ".avi", ".mov", ".mkv", ".webm")


def receive_video(stream, length, filename, folder):
    if type(length) is not int or not 0 < length <= MAX_VIDEO_BYTES:
        raise ValueError("请选择非空且不超过 512 MB 的视频")
    suffix = Path(filename).suffix.lower()
    if suffix not in VIDEO_EXTENSIONS:
        raise ValueError("请选择 MP4、AVI、MOV、MKV 或 WebM 视频文件")
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    # Never use the supplied filename as a destination path. Partial/invalid
    # imports are retained locally for inspection, never recursively cleaned.
    path = folder / (uuid.uuid4().hex + suffix)
    partial = path.with_suffix(path.suffix + ".part")
    remaining = length
    with partial.open("xb") as output:
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ValueError("视频导入中断，请重新选择文件")
            output.write(chunk)
            remaining -= len(chunk)
    partial.replace(path)
    capture = cv2.VideoCapture(str(path))
    try:
        ok, frame = capture.read() if capture.isOpened() else (False, None)
        if not ok or frame is None:
            raise ValueError("未读到有效视频画面，请检查文件或换一种视频编码")
    finally:
        capture.release()
    return path
