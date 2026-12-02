"""Inspect a running workbench and report live camera measurements without actuating hardware."""
import argparse
import json
from urllib.request import urlopen


def read_api(url, endpoint):
    with urlopen(url.rstrip("/") + "/api/" + endpoint, timeout=5) as response:
        return json.load(response)


def live_state(url):
    return read_api(url, "state")


def live_camera(state, role):
    stream = state if role == "single" else state["dual"]["streams"][role]
    if stream["source"] != "camera" or not stream["frame_fresh"]:
        raise SystemExit(f"请先在工作台打开 {role} 的真实相机并等待新鲜画面。")
    return stream


def report(values):
    print(json.dumps(values, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="读取已启动的单路真实相机观测")
    parser.add_argument("url", help="工作台本机地址")
    args = parser.parse_args()
    state = live_camera(live_state(args.url), "single")
    report({k: state[k] for k in ("source", "camera", "image_size", "frame_age_ms", "observation", "location")})
