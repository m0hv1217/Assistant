"""CLI 薄壳：引导式 5 姿势自动注册

逻辑全部在 cv.face.register.register_auto，这里只做参数解析与分发。
参数名、提示文案与旧脚本 tests/test_auto_register.py 保持一致。

用法（在 CV 目录下）：
    python tools/register_face_auto.py --name "张三"
    python tools/register_face_auto.py --name "张三" --interval 300
    python tools/register_face_auto.py --name "张三" --per-pose 3
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2

# 让 cv 包可导入（tools/ 的上一级就是 CV 根目录）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cv.face.register import POSES, register_auto


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True, help="注册姓名")
    parser.add_argument("--camera", type=int, default=0, help="摄像头编号")
    parser.add_argument("--interval", type=int, default=500,
                        help="拍照间隔（毫秒），默认 500")
    parser.add_argument("--per-pose", type=int, default=2,
                        help="每种姿势最多采集样本数，默认 2")
    parser.add_argument("--countdown", type=float, default=3.0,
                        help="开始前倒计时秒数，默认 3")
    return parser


def main(argv=None):
    args = _build_parser().parse_args(argv)
    try:
        register_auto(
            name=args.name,
            interval_ms=args.interval,
            poses=POSES,
            camera_id=args.camera,
            per_pose=args.per_pose,
            pre_countdown=args.countdown,
        )
    except KeyboardInterrupt:
        print("\n[中断]")
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
