#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""register_speaker.py —— 已迁移到 ASR/utils/register_speaker.py（此文件仅转发旧命令）"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
print("已迁移到 ASR/utils/register_speaker.py")
from utils.register_speaker import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
