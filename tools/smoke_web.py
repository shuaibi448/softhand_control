"""Read-only startup check for the gesture control console."""
import json
from urllib.request import urlopen


def run_smoke(app):
    with urlopen(app.url+"api/state?seq=0", timeout=5) as stream:
        state = json.load(stream)
    if state["controller"]["connected"] or state["controller"]["armed"]:
        raise RuntimeError("程序启动时意外连接或使能")
    if state["bus_kind"] != "HLS实机" or set(state["meta"]["sources"]) != {"摄像头","视频回放"}:
        raise RuntimeError("可选设备与实机入口不一致")
    print("实机入口待命，未连接串口")
    return False
