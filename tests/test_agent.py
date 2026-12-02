"""Retired actions must never dispatch to a device or start a synthetic run."""
import pytest
from object_grasp.app import Workbench

@pytest.mark.parametrize("action", ["agent_start","agent_tick","agent_llm_decide","run","reset_demo","demo_calibrate"])
def test_removed_grasp_actions_cannot_start_hardware(action, tmp_path, monkeypatch):
    monkeypatch.setattr('object_grasp.app.ROOT', tmp_path)
    work = Workbench()
    try:
        with pytest.raises(ValueError):
            work.action(action, {})
        assert not work.hand_bench.hand.connected
        assert work.trials.current is None
        assert not (tmp_path/'logs/object_grasp/agent_runs').exists()
    finally:
        work.close()
