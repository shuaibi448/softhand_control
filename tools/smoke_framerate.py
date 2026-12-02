"""读取指定实机相机的请求帧率、驱动报告和实际收帧率。"""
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
    report({k: stream[k] for k in ("camera", "image_size", "requested_fps", "driver_fps",
                                   "capture_fps", "frame_age_ms")})
    if stream["capture_fps"] <= 0:
        parser.exit(1, "收帧样本不足，请稍后重新读取。\n")
