"""读取真实相机上的 YOLO 检测结果。"""
import argparse

if __package__:
    from .smoke_object_grasp import live_camera, live_state, report
else:
    from smoke_object_grasp import live_camera, live_state, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="已启动的工作台本机地址")
    parser.add_argument("--role", choices=("single", "palm", "elbow"), default="single")
    args = parser.parse_args()
    stream = live_camera(live_state(args.url), args.role)
    obs = stream["observation"]
    if stream["detector"] != "yolo" or not obs or obs.get("detector") != "yolo":
        parser.exit(1, "请在该相机选择 YOLO，并等待当前类别的实物检测结果。\n")
    report(dict(camera=stream["camera"], detector=stream["detector"], target=stream["target_class"],
                image_size=stream["image_size"], observation=obs, location=stream["location"]))
