"""Planning capability profile. It never changes servo configuration or sends commands."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from datetime import datetime

FINGERS = {
    'thumb': {'zh': '拇指', 'en': 'Thumb', 'channels': ['thumb_root', 'thumb_mid', 'thumb_tip']},
    'index': {'zh': '食指', 'en': 'Index', 'channels': ['index']},
    'middle': {'zh': '中指', 'en': 'Middle', 'channels': ['middle']},
    'ring': {'zh': '无名指', 'en': 'Ring', 'channels': ['ring']},
}


class HandCapabilities:
    def __init__(self, path):
        self.path = Path(path)
        self.enabled = list(FINGERS)
        self.note = ''
        self.revision = 0
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding='utf-8'))
            self.configure(saved.get('enabled_fingers'), saved.get('note', ''))

    def configure(self, enabled, note=''):
        if (not isinstance(enabled, list) or not enabled or any(not isinstance(v, str) for v in enabled)
                or len(set(enabled)) != len(enabled) or any(v not in FINGERS for v in enabled)):
            raise ValueError('请至少选择一根已配置手指，不允许未知或重复手指 / Select unique supported fingers')
        if not isinstance(note, str) or len(note) > 500:
            raise ValueError('能力备注最多500字 / Capability note: at most 500 characters')
        self.enabled = [name for name in FINGERS if name in enabled]
        self.note = note
        self.revision += 1

    def snapshot(self):
        channels = [ch for name in self.enabled for ch in FINGERS[name]['channels']]
        return {'revision': self.revision, 'enabled_fingers': list(self.enabled), 'finger_count': len(self.enabled),
                'channels': channels, 'channel_count': len(channels), 'note': self.note,
                'fingers': [{'id': name, **info, 'enabled': name in self.enabled} for name, info in FINGERS.items()],
                'scope': 'planning_only', 'motion_limits_verified': False, 'hardware_motion_available': False,
                'verified_grasp_templates': []}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            backup = self.path.with_name(self.path.name + '.bak-' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
            shutil.copy2(self.path, backup)
        document = {'enabled_fingers': self.enabled, 'note': self.note, 'scope': 'planning_only'}
        temporary = self.path.with_name(self.path.name + '.tmp-' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
        temporary.replace(self.path)
        return str(self.path)

    def configure_and_save(self, enabled, note=''):
        previous = (list(self.enabled), self.note, self.revision)
        try:
            self.configure(enabled, note)
            return self.save()
        except Exception:
            self.enabled, self.note, self.revision = previous
            raise
