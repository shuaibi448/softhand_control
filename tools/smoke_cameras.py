"""读取工作台最近一次真实相机搜索结果。"""
import argparse

if __package__:
    from .smoke_object_grasp import read_api, report
else:
    from smoke_object_grasp import read_api, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="已启动的工作台本机地址")
    args = parser.parse_args()
    status = read_api(args.url, "cameras")
    devices = [{k: v for k, v in device.items() if k != "preview"} for device in status["devices"]]
    report(dict(devices=devices, checked=status["checked"], total=status["total"],
                running=status["running"], error=status["error"]))
    if status["running"] or status["cancelled"] or status["error"] or not devices:
        parser.exit(1, "请在相机设置里完成搜索，核对可用相机和物理标签。\n")
