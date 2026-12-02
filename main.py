"""Desktop entry point. Launching the app never connects to a servo bus."""
from __future__ import annotations

import argparse
from datetime import datetime
import logging
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("MPLCONFIGDIR", str(ROOT / "logs" / "matplotlib_cache"))


def setup_logging():
    folder = ROOT / "logs"
    folder.mkdir(exist_ok=True)
    path = folder / ("app_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".log")
    handlers = [logging.FileHandler(path, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers)
    return path


def main():
    parser = argparse.ArgumentParser(description="手势识别与Project10软体手映射；默认仅预览")
    parser.add_argument("--check", action="store_true", help="检查配置、模型、依赖，不创建窗口或连接硬件")
    parser.add_argument("--smoke-ui", action="store_true", help="只读核对实机界面和未连接状态")
    args = parser.parse_args()
    setup_logging()
    if args.check:
        from tools.check_environment import check
        return check()
    from gesture_hand.ui import App
    app = App()
    if args.smoke_ui:
        from tools.smoke_web import run_smoke
        try:
            return int(run_smoke(app))
        finally:
            app.close()
    app.run()
    return 0


if __name__ == "__main__":
    try:
        result = main()
    except Exception as exc:
        logging.exception("软件启动失败")
        # pythonw has no console; make failures visible when double-clicked.
        if sys.stderr is None:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None,
                f"软件未能启动：{exc}\n\n请查看项目 logs 文件夹中的 app 日志。\n"
                "缺少依赖时可运行 tools\\install_offline.bat。",
                "手势软体手 · 启动失败",
                0x10,
            )
        result = 1
    raise SystemExit(result)
