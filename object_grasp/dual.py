"""Two independent role-bound streams; time-window comparison is not hardware synchronization."""
from datetime import datetime
import json
from pathlib import Path
import threading
from .role_geometry import RoleGeometry
from .resolution import validate_resolution
from .framerate import validate_fps
from .capture_format import validate_pixel_format


ROLES = ('palm', 'elbow')


def validate_stream_options(options):
    if not isinstance(options, dict):
        raise ValueError('两路须分别配置 / Configure each stream')
    source = options.get('source')
    if source not in ('camera', 'video'):
        raise ValueError('请选择真实相机或录像 / Select camera or video')
    camera = options.get('camera')
    if source == 'camera' and (type(camera) is not int or not 0 <= camera <= 32):
        raise ValueError('相机编号须为0～32整数 / Camera index must be 0–32')
    video = options.get('video_path', '')
    if source == 'video':
        if not isinstance(video, str) or not video or Path(video).suffix.lower() not in ('.avi', '.mp4', '.mov', '.mkv', '.m4v') or not Path(video).is_file():
            raise ValueError('录像须为已有本地视频文件 / Select an existing local video file')
    detector = options.get('detector', 'hsv')
    target = options.get('target_class', 'bottle')
    if detector not in ('hsv', 'yolo'):
        raise ValueError('请选择 HSV 或 YOLO')
    if not isinstance(target, str) or not 0 < len(target) <= 80:
        raise ValueError('目标类别无效 / Invalid class name')
    resolution = validate_resolution(options.get('resolution', ''))
    binding = options.get('binding')
    if binding is not None and (source != 'camera' or not isinstance(binding, dict)):
        raise ValueError('已审核的实机标定仅适用于匹配的相机')
    return {**({'binding': binding} if binding is not None else {}), 'source': source, 'camera': camera if source == 'camera' else 0, 'detector': detector,
            'target_class': target, 'video_path': str(Path(video).resolve()) if source == 'video' else '',
            'resolution': resolution, 'fps': validate_fps(options.get('fps', 0)),
            'pixel_format': validate_pixel_format(options.get('pixel_format', ''))}


class DualSession:
    def __init__(self, factory, root):
        self.lock = threading.RLock()
        self.streams = {role: factory() for role in ROLES}
        self.streams['palm'].colour = 'green'
        for role, stream in self.streams.items():
            stream.role_label = role
        self.root = Path(root)
        self.revision = 0
        self.window_ms = 100.
        self.options = {}
        self.recording_path = None
        self.closed = False

    def validate(self, settings, window_ms=100):
        from .core import finite_number
        if not isinstance(settings, dict) or set(settings) != set(ROLES):
            raise ValueError('须明确绑定手心和手肘两路 / Bind both palm and elbow roles')
        clean = {role: validate_stream_options(settings[role]) for role in ROLES}
        if all(v['source'] == 'camera' for v in clean.values()) and clean['palm']['camera'] == clean['elbow']['camera']:
            raise ValueError('两路不能占用同一相机编号 / Two roles cannot use the same camera index')
        window = finite_number(window_ms, '收帧配对时间窗')
        if not 0 < window <= 2000:
            raise ValueError('软件时间窗须大于0且不超过2000ms / Invalid comparison window')
        return clean, window

    def start(self, settings, window_ms=100):
        clean, window = self.validate(settings, window_ms)
        profiles = {r: RoleGeometry(self.root.parent / 'calibration_sessions', r, opts['camera'], opts['binding'])
                    for r, opts in clean.items() if opts.get('binding') is not None}
        with self.lock:
            if self.closed:
                raise ValueError('双相机会话已关闭 / Dual session closed')
            self.stop()
            self.revision += 1
            self.window_ms = window
            self.options = clean
            try:
                for role in ROLES:
                    stream = self.streams[role]
                    stream.role_geometry = profiles.get(role)
                    stream.start(**{k: v for k, v in clean[role].items() if k != 'binding'})
            except Exception:
                self.stop()
                raise

    def stop(self, role=None):
        if role is not None and role not in ROLES:
            raise ValueError('未知相机角色 / Invalid camera role')
        with self.lock:
            for name in (ROLES if role is None else (role,)):
                self.streams[name].halt()
            if role is None:
                self.stop_recording()

    def snapshot(self):
        with self.lock:
            states = {}
            for role, stream in self.streams.items():
                state = stream.snapshot()
                for key in ('token', 'events', 'dual', 'capabilities'):
                    state.pop(key, None)
                state['role'] = role
                states[role] = state
            p, e = states['palm'], states['elbow']
            fresh = p['frame_fresh'] and e['frame_fresh']
            delta = abs(p['received_monotonic']-e['received_monotonic'])*1000 if fresh else None
            return {'revision': self.revision, 'streams': states, 'window_ms': self.window_ms,
                    'pair': {'both_fresh': bool(fresh), 'delta_ms': round(delta, 2) if delta is not None else None,
                             'within_window': bool(fresh and delta <= self.window_ms),
                             'frames': {r: {'epoch': s['epoch'], 'sequence': s['sequence']} for r, s in states.items()},
                             'hardware_synchronized': False, 'spatially_fused': False},
                    'recording': any(s['recording'] and s['recording']['active'] for s in states.values()),
                    'recording_path': str(self.recording_path) if self.recording_path else None,
                    'active': any(s['running'] for s in states.values())}

    def recording_options(self):
        roles = {}
        for role, options in self.options.items():
            geometry = self.streams[role].role_geometry
            if geometry is not None and options.get('binding'):
                binding = dict(options['binding'], recorded_profile=geometry.recorded_profile)
                roles[role] = dict(options, binding=binding)
            else:
                roles[role] = options
        return roles

    def start_recording(self, capabilities, camera_role_epochs=None):
        with self.lock:
            state = self.snapshot()
            if state['recording']:
                raise ValueError('请先停止当前录像 / Stop current recording first')
            if not state['pair']['both_fresh']:
                raise ValueError('两路均须有新鲜画面后再录像 / Fresh frames required from both roles')
            folder = self.root / ('dual_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
            folder.mkdir(parents=True, exist_ok=False)
            self.recording_path = folder
            document = {'roles': self.recording_options(), 'capabilities': capabilities, 'window_ms': self.window_ms,
                        'timing': 'PC read-completion timestamps, not exposure synchronization',
                        'playback': 'FFV1 AVI is lossless; authoritative timing is in each frames.jsonl'}
            with (folder / 'session.json').open('x', encoding='utf-8') as stream:
                json.dump(document, stream, ensure_ascii=False, indent=2)
            try:
                for role in ROLES:
                    self.streams[role].start_recording(folder / role, camera_role_epochs=camera_role_epochs or {})
            except Exception:
                self.stop_recording()
                raise
            return {'path': str(folder)}

    def stop_recording(self, *, session_only=False):
        with self.lock:
            errors = []
            for stream in self.streams.values():
                with stream.lock:
                    if session_only and stream.recorder and stream.recorder.trial_identity:
                        continue
                    try:
                        stream.stop_recording()
                    except OSError as exc:
                        errors.append(str(exc))
            if errors:
                raise OSError('\n'.join(errors))

    def close(self):
        with self.lock:
            self.closed = True
            for stream in self.streams.values():
                stream.close()
