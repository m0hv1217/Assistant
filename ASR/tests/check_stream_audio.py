#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""check_stream_audio.py —— 已合并到 utils/check_audio.py 的 stream 模式（本文件仅做转发）。"""
import runpy
import sys
from pathlib import Path

_TARGET = Path(__file__).resolve().parent.parent / "utils" / "check_audio.py"
print("[提示] 已合并到 utils/check_audio.py stream 模式（本脚本自动转发）", file=sys.stderr)
sys.argv = [str(_TARGET), "stream", *sys.argv[1:]]
runpy.run_path(str(_TARGET), run_name="__main__")
