"""Generate a ChArUco calibration board from a JSON spec, with conflict and dimension checks.

Usage:
    python tools/make_charuco_board.py                    # use config/charuco_board.json
    python tools/make_charuco_board.py --out charuco_board
    python tools/make_charuco_board.py --set square_mm=29.8 --set verify_bar_mm=100
    python tools/make_charuco_board.py --config other.json --quiet

Exit codes: 0 = artwork written, 2 = blocking geometry error (nothing written).
Conflicts (e.g. a sheet size labelled A3 that is not A3) are printed and stored in
the spec sheet, but do not block: the artwork is still generated so the numbers can
be reviewed.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from object_grasp import charuco_board as cb  # noqa: E402

LEVEL_TAG = {'error': '错误', 'conflict': '冲突', 'warning': '提示', 'info': '信息'}


def coerce(value):
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            continue
    if value.lower() in ('true', 'false'):
        return value.lower() == 'true'
    if value.lower() in ('none', 'null', ''):
        return None
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成 ChArUco 标定板图纸与规格说明')
    parser.add_argument('--config', default=str(ROOT / 'config' / 'charuco_board.json'))
    parser.add_argument('--out', default=str(ROOT / 'charuco_board'))
    parser.add_argument('--stem', default=None, help='输出文件名前缀（默认由尺寸与阵列组成）')
    parser.add_argument('--set', action='append', default=[], metavar='KEY=VALUE',
                        help='覆盖配置项，可重复，例：--set verify_bar_mm=100')
    parser.add_argument('--quiet', action='store_true', help='只打印结论')
    args = parser.parse_args(argv)

    data = json.loads(Path(args.config).read_text(encoding='utf-8'))
    for override in args.set:
        if '=' not in override:
            parser.error(f'--set 需要 KEY=VALUE：{override}')
        key, value = override.split('=', 1)
        data[key.strip()] = coerce(value.strip())
    spec = cb.BoardSpec.from_dict(data)

    findings = cb.inspect(spec)
    if not args.quiet:
        print(f'配置：{args.config}')
        print(f'板材 {spec.width_mm:g}×{spec.height_mm:g}mm，阵列 {spec.squares_x}×{spec.squares_y}，'
              f'方格 {spec.square_mm:g}mm，marker {spec.marker_mm:g}mm，{spec.dictionary}')
        for item in findings['items']:
            print(f'  [{LEVEL_TAG[item["level"]]}] {item["code"]}: {item["message"]}')
    if findings['blocking']:
        print('\n存在阻断性几何错误，未生成文件。修改配置后重试。', file=sys.stderr)
        return 2
    if findings['conflicts']:
        print(f'\n注意：{len(findings["conflicts"])} 项规格冲突需要拍板（见上方「冲突」行）。',
              file=sys.stderr)

    outputs = cb.write_outputs(spec, args.out, args.stem)
    report = outputs['report']
    failed = [check for check in report['checks'] if not check['ok']]
    print(f'\n母版：{outputs["png"]}  {report["pixels"][0]}×{report["pixels"][1]} px')
    print(f'矢量：{outputs["svg"]}')
    print(f'规格：{outputs["spec"]}')
    print(f'校验：{outputs["verify"]}（{len(report["checks"]) - len(failed)}/{len(report["checks"])} 通过）')
    print(f'预览：{outputs["preview"]}')
    if failed:
        print('\n尺寸校验未通过：', file=sys.stderr)
        for check in failed:
            print(f'  {check["name"]}：期望 {check["expected"]}，实测 {check["actual"]}', file=sys.stderr)
        return 1
    print('尺寸校验通过：图像尺寸、图案外框、24 个 marker 的 ID/边长/中心位置全部与声明一致。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
