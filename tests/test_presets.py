import json
from pathlib import Path

import pytest

from gesture_hand.presets import PresetStore, validate_sequence


def steps(delta=100, wait=0):
    return [{"names": ["index"], "deltas": {"index": delta}, "wait": wait}]


@pytest.fixture
def store(tmp_path):
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"sequence_presets": {"原动作": steps()}}), encoding="utf-8")
    return PresetStore(tmp_path / "actions.json", seed)


def test_crud_persists_without_modifying_seed(store):
    seed = store.path.parent / "seed.json"
    before = seed.read_bytes()
    store.save("新动作", steps(200), revision=store.revision)
    reloaded = PresetStore(store.path, seed)
    assert reloaded.data["新动作"] == steps(200)
    reloaded.save("改名", steps(300), original="新动作", revision=reloaded.revision)
    assert "新动作" not in reloaded.data and reloaded.data["改名"] == steps(300)
    reloaded.delete("改名", revision=reloaded.revision)
    backups = list(store.path.parent.glob("actions.json.bak-*"))
    assert len(backups) == 3
    assert any("改名" in json.loads(p.read_text(encoding="utf-8"))["presets"] for p in backups)
    assert seed.read_bytes() == before


def test_deleting_first_preset_keeps_backup_and_empty_list_stays_empty(store):
    store.delete("原动作", revision=store.revision)
    backup, = store.path.parent.glob("actions.json.bak-*")
    assert "原动作" in json.loads(backup.read_text(encoding="utf-8"))["presets"]
    assert PresetStore(store.path, store.path.parent / "seed.json").data == {}


def test_stale_editor_and_duplicate_name_do_not_overwrite(store):
    old = store.revision
    store.save("新动作", steps(), revision=old)
    with pytest.raises(ValueError, match="已变化"):
        store.save("原动作", steps(900), original="原动作", revision=old)
    with pytest.raises(ValueError, match="已存在"):
        store.save("新动作", steps(), revision=store.revision)
    assert store.data["原动作"] == steps()


def test_atomic_write_failure_preserves_file_and_memory(store, monkeypatch):
    store.save("新动作", steps(), revision=store.revision)
    before, revision = store.path.read_bytes(), store.revision
    def fail_replace(*args):
        raise OSError("disk unavailable")
    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError):
        store.save("原动作", steps(300), original="原动作", revision=revision)
    assert store.path.read_bytes() == before and store.revision == revision


def test_corrupt_file_is_not_overwritten(store):
    store.path.write_text("broken", encoding="utf-8")
    loaded = PresetStore(store.path, store.path.parent / "seed.json")
    assert loaded.load_error and "原动作" in loaded.data
    with pytest.raises(ValueError, match="读取失败"):
        loaded.save("新动作", steps(), revision=loaded.revision)
    assert store.path.read_text(encoding="utf-8") == "broken"


@pytest.mark.parametrize("bad", [None, True, 1.5, 20001, float("nan")])
def test_invalid_channel_targets_are_rejected(bad):
    with pytest.raises(ValueError):
        validate_sequence(steps(bad))


@pytest.mark.parametrize("bad", [-1, 3601, float("inf"), float("nan"), True, None])
def test_invalid_dwell_is_rejected(bad):
    with pytest.raises(ValueError):
        validate_sequence(steps(wait=bad))


def test_empty_duplicate_unknown_and_missing_targets_are_rejected():
    for sequence in [[], [{"names": [], "deltas": {}, "wait": 0}],
                     [{"names": ["index", "index"], "deltas": {"index": 100}, "wait": 0}],
                     [{"names": ["little"], "deltas": {"little": 100}, "wait": 0}],
                     [{"names": ["index"], "deltas": {}, "wait": 0}]]:
        with pytest.raises(ValueError):
            validate_sequence(sequence)
