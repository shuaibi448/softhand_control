"""列出当前实物标定版本下的独立尺测记录。"""
import argparse

if __package__:
    from .smoke_object_grasp import read_api, report
else:
    from smoke_object_grasp import read_api, report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="已启动的工作台本机地址")
    args = parser.parse_args()
    data = read_api(args.url, "intrinsics/validation")
    current = [item for item in data["history"] if item["current_fit"]]
    report(current)
    if not current:
        parser.exit(1, "本组当前参数尚无独立尺测记录。\n")
