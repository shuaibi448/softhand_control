"""Atomic JSON persistence for physical trial records."""
import json
import time
import uuid


def _atomic_write(path, document):
    temporary = path.with_name(path.name + '.tmp-' + uuid.uuid4().hex[:8])
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(document, stream, ensure_ascii=False, indent=2)
    # A Windows reader can briefly prevent replacement while holding the old file open.
    for delay in (0.02, 0.05, 0.1, None):
        try:
            temporary.replace(path)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, 'winerror', None) not in (5, 32):
                raise
            time.sleep(delay)
