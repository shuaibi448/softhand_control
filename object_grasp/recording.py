"""Original-resolution lossless frame recording with authoritative per-frame read times."""
from datetime import datetime
import json
import math

import cv2


class FrameRecording:
    def __init__(self, folder, provenance, nominal_fps, *, camera_role_check=None, trial_identity=None):
        folder.mkdir(parents=True, exist_ok=False)
        self.folder = folder
        self.provenance = provenance
        self.camera_role_check = camera_role_check
        self.trial_identity = trial_identity if provenance == 'camera' else None
        self.fps = nominal_fps if math.isfinite(nominal_fps) and nominal_fps > 0 else 20.
        self.writer = None
        self.index = (folder / 'frames.jsonl').open('x', encoding='utf-8')
        self.count = 0
        self.size = None
        self.active = True
        self.error = ''
        self.close_error = ''
        self.stop_reason = None
        self.finalized = False
        self.first_stamp = self.last_stamp = None

    def write(self, frame, stamp, wall_time, sequence, epoch, media_position_ms=None):
        if not self.active:
            return
        size = (frame.shape[1], frame.shape[0])
        try:
            if any(v % 2 for v in size):
                raise ValueError('当前录像后端可能裁切奇数尺寸，拒绝录制 / Odd frame dimensions risk cropping; recording refused')
            if self.size and self.size != size:
                raise ValueError('画面尺寸改变，记录已结束，请重新开始 / Resolution changed; restart recording')
            if self.writer is None:
                self.size = size
                self.writer = cv2.VideoWriter(str(self.folder / 'frames.avi'), cv2.VideoWriter_fourcc(*'FFV1'), self.fps, size)
                if not self.writer.isOpened():
                    raise RuntimeError('无法启用FFV1无损录像 / FFV1 lossless recording unavailable')
            self.writer.write(frame)
            row = {'frame': self.count, 'sequence': sequence, 'epoch': epoch,
                   'received_monotonic': stamp, 'received_wall_time': wall_time,
                   'media_position_ms': media_position_ms, 'image_size': list(size),
                   'source': self.provenance, 'hardware_exposure_timestamp': False}
            if self.trial_identity is not None:
                row['trial_id'], row['trial_role'] = self.trial_identity
            self.index.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
            self.index.flush()
            self.count += 1
            if self.first_stamp is None:
                self.first_stamp = stamp
            self.last_stamp = stamp
        except Exception as error:
            self.error = str(error)
            self.close('recording_error')

    def snapshot(self):
        return {'active': self.active, 'path': str(self.folder), 'frames': self.count,
                'trial_id': self.trial_identity[0] if self.trial_identity else None,
                'image_size': list(self.size) if self.size else None, 'error': self.close_error or self.error,
                'finalize_pending': not self.active and not self.finalized,
                'nominal_playback_fps': self.fps, 'first_received': self.first_stamp, 'last_received': self.last_stamp,
                'timing_source': 'frames.jsonl, not AVI playback rate', 'codec': 'FFV1', 'lossless': True}

    def close(self, reason='user_stopped'):
        if self.finalized:
            return
        self.active = False
        if self.stop_reason is None:
            self.stop_reason = reason
        path = self.folder / 'frames.avi'
        try:
            if self.writer is not None:
                self.writer.release()
                self.writer = None
            path = self.folder / 'frames.jsonl'
            self.index.close()
            path = self.folder / 'recording.json'
            if path.exists():
                raise FileExistsError('已有录像报告，请核对目录')
            report = dict(self.snapshot(), error=self.error, finalize_pending=False, stop_reason=self.stop_reason,
                          closed_at=datetime.now().astimezone().isoformat())
            if self.camera_role_check is not None:
                report['camera_role_check'] = self.camera_role_check
            temp = path.with_suffix('.json.tmp')
            with temp.open('w', encoding='utf-8') as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            temp.replace(path)
        except Exception as exc:
            self.close_error = f'录像保存失败，请重试：{path}（{exc}）'
            # A failed codec/index flush can affect the recorded data even if the
            # manifest subsequently saves. Preserve that evidence in the report.
            if path.name != 'recording.json':
                data_error = f'录像完整性待核对：{path}（{exc}）'
                if data_error not in self.error:
                    self.error = ' / '.join(filter(None, (self.error, data_error)))
            raise OSError(self.close_error) from exc
        self.close_error = ''
        self.finalized = True
