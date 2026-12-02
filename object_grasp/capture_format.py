"""Explicit UVC transport format requests; driver reports are not capability proofs."""
import cv2


def validate_pixel_format(value):
    if value not in ('', 'MJPG', 'YUY2'):
        raise ValueError('请选择默认、MJPEG或YUY2视频格式')
    return value


def request_pixel_format(capture, value):
    if value and not capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*value)):
        raise ValueError(f'相机驱动拒绝请求格式 {value}，请选择相机默认或其他格式')


def reported_pixel_format(capture):
    value = getattr(capture, 'get', lambda _: 0)(cv2.CAP_PROP_FOURCC)
    try:
        code = int(value)
        name = ''.join(chr((code >> (8*i)) & 255) for i in range(4))
        return name if all(32 <= ord(c) <= 126 for c in name) else None
    except (ValueError, TypeError, OverflowError):
        return None
