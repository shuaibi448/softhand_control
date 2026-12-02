"""Startup must work by double-click and preserve command-line diagnostics."""
import json
import os
from pathlib import Path
import subprocess
import time
import venv

import pytest

from gesture_hand import preferences

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("text", [None, "broken json", "[]", '{"source":"模拟演示","bus_kind":"模拟总线"}', '{"source": "unknown"}', '{"theme": "粉色"}'])
def test_missing_or_invalid_ui_state_falls_back_to_dark_defaults(tmp_path, text):
    path = tmp_path / "ui_state.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert preferences.load_state(path) == {"source": "摄像头", "theme": "深色",
                                            "bus_kind": "HLS实机", "port": ""}


def test_remember_source_theme_bus_and_port(tmp_path):
    path = tmp_path / "logs" / "ui_state.json"
    preferences.save_state({"source": "摄像头", "theme": "浅色",
                            "bus_kind": "HLS实机", "port": " COM3 "}, path)
    assert preferences.load_state(path) == {"source": "摄像头", "theme": "浅色",
                                            "bus_kind": "HLS实机", "port": "COM3"}
    assert json.loads(path.read_text(encoding="utf-8")) == {"source": "摄像头", "theme": "浅色",
                                                           "bus_kind": "HLS实机", "port": "COM3"}
    preferences.save_state({"source": "摄像头", "theme": "深色",
                            "bus_kind": "HLS实机", "port": ""}, path)
    assert preferences.load_state(path) == {"source": "摄像头", "theme": "深色",
                                            "bus_kind": "HLS实机", "port": ""}


def test_old_state_file_without_theme_still_loads(tmp_path):
    path = tmp_path / "ui_state.json"
    path.write_text('{"source": "摄像头"}', encoding="utf-8")
    assert preferences.load_state(path) == {"source": "摄像头", "theme": "深色",
                                            "bus_kind": "HLS实机", "port": ""}


def test_save_state_rejects_unknown_values(tmp_path):
    with pytest.raises(ValueError):
        preferences.save_state({"source": "魔法画面", "theme": "深色"}, tmp_path / "ui_state.json")
    with pytest.raises(ValueError):
        preferences.save_state({"source": "摄像头", "theme": "粉色"}, tmp_path / "ui_state.json")
    with pytest.raises(ValueError):
        preferences.save_state({"source": "摄像头", "theme": "深色",
                                "bus_kind": "蓝牙总线", "port": ""}, tmp_path / "ui_state.json")
    with pytest.raises(ValueError):
        preferences.save_state({"source": "摄像头", "theme": "深色",
                                "bus_kind": "HLS实机", "port": "x" * 33}, tmp_path / "ui_state.json")
    with pytest.raises(ValueError):
        preferences.save_state({"source": "摄像头", "theme": "深色",
                                "bus_kind": "HLS实机", "port": 3}, tmp_path / "ui_state.json")


@pytest.fixture
def launch_project(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows batch launcher")
    root = tmp_path / "中文项目 with spaces"
    root.mkdir()
    (root / "启动.bat").write_bytes((ROOT / "启动.bat").read_bytes())
    venv.EnvBuilder(with_pip=False).create(root / ".venv")
    (root / "main.py").write_text(
        "import json, pathlib, sys, site, os\n"
        "pathlib.Path('launched.json').write_text(json.dumps({"
        "'argv': sys.argv[1:], 'no_console': sys.stderr is None, "
        "'executable': sys.executable, 'user_site_enabled': site.ENABLE_USER_SITE, "
        "'conda_env': os.environ.get('CONDA_DEFAULT_ENV'), "
        "'cwd': str(pathlib.Path.cwd())}), encoding='utf-8')\n"
        "raise SystemExit(7 if '--fail' in sys.argv else 0)\n",
        encoding="utf-8",
    )
    return root


def run_launcher(root, arguments="", *, use_real_conda=False):
    # Pass a single command string so cmd retains its required /s /c quoting.
    environment = os.environ.copy()
    if not use_real_conda:
        # Isolate the legacy fallback from any real shoushi on the test host.
        environment["USERPROFILE"] = str(root / "empty_profile")
    return subprocess.run(
        f'cmd.exe /d /s /c ""{root / "启动.bat"}" {arguments}"',
        cwd=root.parent,
        input="",
        capture_output=True,
        text=True,
        timeout=15,
        env=environment,
    )


def test_launcher_double_click_without_console(launch_project):
    result = run_launcher(launch_project)
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = launch_project / "launched.json"
    deadline = time.monotonic() + 5
    while not evidence.exists() and time.monotonic() < deadline:
        time.sleep(.02)
    data = json.loads(evidence.read_text(encoding="utf-8"))
    assert data["argv"] == [] and data["no_console"] is True
    assert data["cwd"] == str(launch_project)
    assert Path(data["executable"]) == launch_project / ".venv/Scripts/pythonw.exe"
    assert data["user_site_enabled"] is False


def test_launcher_arguments_and_failure_exit_code(launch_project):
    result = run_launcher(launch_project, '--fail --title "two words"')
    assert result.returncode == 7, result.stdout + result.stderr
    data = json.loads((launch_project / "launched.json").read_text(encoding="utf-8"))
    assert data["argv"] == ["--fail", "--title", "two words"]
    assert data["cwd"] == str(launch_project)


@pytest.mark.parametrize("arguments", ["--check", ""])
def test_launcher_prefers_shoushi_and_isolates_user_packages(launch_project, arguments):
    filename = "python.exe" if arguments else "pythonw.exe"
    expected = Path(os.environ["USERPROFILE"]) / "miniconda3/envs/shoushi" / filename
    if not expected.is_file():
        pytest.skip("The configured shoushi environment is not installed")
    result = run_launcher(launch_project, arguments, use_real_conda=True)
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = launch_project / "launched.json"
    deadline = time.monotonic() + 5
    while not evidence.exists() and time.monotonic() < deadline:
        time.sleep(.02)
    data = json.loads(evidence.read_text(encoding="utf-8"))
    assert Path(data["executable"]) == expected
    assert data["conda_env"] == "shoushi"
    assert data["user_site_enabled"] is False
    assert data["no_console"] is (not bool(arguments))
