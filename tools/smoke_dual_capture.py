"""Check a running physical dual-camera session without changing device state."""
import argparse
import json
if __package__:
    from .smoke_object_grasp import live_state
else:
    from smoke_object_grasp import live_state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="核对已启动的两路真实相机及收帧时间窗")
    parser.add_argument("url", help="工作台本机地址")
    args = parser.parse_args()
    dual = live_state(args.url)["dual"]
    report = {"pair": dual["pair"], "roles": {r: {k: s[k] for k in
              ("source", "camera", "image_size", "frame_age_ms", "frame_fresh")} for r, s in dual["streams"].items()}}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not all(s["source"] == "camera" and s["frame_fresh"] for s in report["roles"].values()) or not dual["pair"]["within_window"]:
        parser.exit(1, "请核对双路实物相机、帧龄与当前配对时间窗。\n")
