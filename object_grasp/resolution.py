"""Requested capture modes are never advertised as verified device capabilities."""
MODES = ('640x480', '800x600', '1280x720', '1280x960', '1600x1200', '1920x1080',
         '2560x1440', '3280x2464', '3840x2160')


def validate_resolution(value):
    if value not in ('', *MODES):
        raise ValueError('请选择默认或列表中的请求分辨率')
    return value


def request_resolution(capture, value):
    if value:
        import cv2
        width, height = map(int, value.split('x'))
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)


def verify_resolution(frame, value):
    actual = f'{frame.shape[1]}x{frame.shape[0]}'
    if value and actual != value:
        raise ValueError(f'请求分辨率 {value}，相机实际输出 {actual}；未开始采集，请换一个档位或选择相机默认')
    return actual
