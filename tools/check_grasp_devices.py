"""List real serial ports or read the six HLS feedback channels. Never issues a movement."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from object_grasp.actions.backends import serial_ports
from object_grasp.hand_bench import HandBench


def main():
    parser = argparse.ArgumentParser(description="列出实际串口，指定 --port 后读取六路基准及运动状态")
    parser.add_argument('--port', help='现场核实属于软体手的串口名称')
    args = parser.parse_args()
    ports = serial_ports()
    if not args.port:
        print(json.dumps({'ports': ports, 'connected': False}, ensure_ascii=False))
        return
    if args.port not in ports:
        parser.error('该串口未枚举到，请检查连接和驱动')
    bench = HandBench()
    try:
        baseline = bench.action('hand_connect', {'port': args.port})['baseline']
        print(json.dumps(dict(port=args.port, baseline=baseline, feedback=bench.feedback()),
                         ensure_ascii=False, indent=2))
    finally:
        if bench.hand.connected:
            bench.disconnect()


if __name__ == '__main__':
    main()
