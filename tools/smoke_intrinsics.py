"""核对当前实机采集组和标定拟合结果。"""
import argparse

if __package__:
    from .smoke_object_grasp import live_camera, live_state, read_api, report
else:
    from smoke_object_grasp import live_camera, live_state, read_api, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="已启动的工作台本机地址")
    args = parser.parse_args()
    cal = read_api(args.url, "intrinsics")
    group = cal["session"]
    if not group:
        parser.exit(1, "请先在工作台建立或恢复实物标定组。\n")
    stream = live_camera(live_state(args.url), group["role"])
    report(dict(group=group["id"], role=group["role"], label=group["camera_label"],
                live_camera=stream["camera"], live_size=stream["image_size"],
                collected_size=group["image_size"], selected=cal["selected"], result=group["result"]))
    if (group["camera_id"] != stream["camera"] or group["image_size"] != stream["image_size"]
            or cal["busy"] or cal["error"] or not group["result"]):
        parser.exit(1, "请核对实机编号、分辨率及本组拟合状态。\n")
