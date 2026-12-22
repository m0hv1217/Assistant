#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
register_speaker.py —— 声纹注册 CLI（薄壳，只做参数解析）

用法：
    cd /d "E:\\...\\Assistant\\ASR"
    python utils\\register_speaker.py
    python utils\\register_speaker.py --samples 12
    python utils\\register_speaker.py --model path/to/xxx.onnx

核心逻辑（采集 / 提取 / 入库）在 speaker/register.py。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import speaker.register as register_core  # noqa: E402
from speaker.register import (  # noqa: E402
    DEFAULT_DATA_DIR,
    DEFAULT_SAMPLES,
    DURATION_SEC,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="声纹注册工具（支持批量补录）",
    )
    parser.add_argument("--model", default=None,
                        help="模型路径（默认从 active_models.json 读 ASR.speaker）")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR,
                        help="数据目录（相对 ASR/，默认 data/speaker）")
    parser.add_argument("--duration", type=float, default=DURATION_SEC,
                        help="每段录音时长（秒，默认 5）")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES,
                        help="本次录制段数（默认 8）")
    args = parser.parse_args(argv)

    try:
        return register_core.run(
            samples=args.samples,
            model=args.model,
            data_dir=args.data_dir,
            duration=args.duration,
        )
    except KeyboardInterrupt:
        print("\n[中断]")
        return 130


if __name__ == "__main__":
    sys.exit(main())
