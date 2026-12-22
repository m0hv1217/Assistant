"""CLI 薄壳：人脸注册 / 识别 / 管理

逻辑全部在 cv.face.register，这里只做参数解析与分发。参数名、提示文案
与旧脚本 tests/test_register.py 保持一致（旧命令仍可用）。

用法（在 CV 目录下）：
    python tools/register_face.py register --name 张三
    python tools/register_face.py register --name 张三 --image "C:/photo.jpg"
    python tools/register_face.py list
    python tools/register_face.py delete --name 张三
    python tools/register_face.py recognize --image "C:/photo.jpg"
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import cv2

# 让 cv 包可导入（tools/ 的上一级就是 CV 根目录）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cv.face.register import (
    delete_person,
    list_persons,
    recognize_from_image,
    register,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="人脸注册 / 识别 / 管理",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_reg = sub.add_parser("register", help="注册一个人")
    p_reg.add_argument("--name", required=True, help="姓名")
    p_reg.add_argument("--image", default=None, help="从图片注册（不加则用摄像头）")
    p_reg.set_defaults(func=lambda a: register(a.name, a.image))

    p_list = sub.add_parser("list", help="列出已注册的人")
    p_list.set_defaults(func=lambda a: list_persons())

    p_del = sub.add_parser("delete", help="删除某人")
    p_del.add_argument("--name", required=True)
    p_del.set_defaults(func=lambda a: delete_person(a.name))

    p_rec = sub.add_parser("recognize", help="识别单张图片")
    p_rec.add_argument("--image", required=True)
    p_rec.set_defaults(func=lambda a: recognize_from_image(a.image))

    return parser


def main(argv=None):
    args = _build_parser().parse_args(argv)
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\n[中断]")
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
