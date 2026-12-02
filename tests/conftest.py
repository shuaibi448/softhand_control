import os
from pathlib import Path
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MPLCONFIGDIR", str(ROOT / "logs" / "matplotlib_cache"))


@pytest.fixture(autouse=True)
def isolated_manual_snapshots(tmp_path, monkeypatch):
    from gesture_hand import robot
    monkeypatch.setattr(robot, "_snapshot_file", lambda: tmp_path / "logs" / "base_snapshots.json")
