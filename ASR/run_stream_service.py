"""启动 Stream ASR 服务"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# 2026-12-04：项目根也要在搜索路径里。声纹认人要读项目根的 profiles 包
# （人物档案库），否则 ASR 服务（工作目录是 ASR/）会报
# ModuleNotFoundError: No module named 'profiles'，然后悄悄退回那个空的旧库，
# 表现就是「录了 15 段声纹，一句话都认不出人」。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.append(str(_PROJECT_ROOT))

import uvicorn
from stream.config import load_stream_config


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--model", default=None,
                        help="nemotron-560ms | nemotron-160ms")
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    cfg = load_stream_config()
    host = args.host or cfg.host
    port = args.port or cfg.port
    model = args.model or cfg.model

    print("=" * 60)
    print(f" Stream ASR 服务启动")
    print(f" 地址:   http://{host}:{port}")
    print(f" 文档:   http://{host}:{port}/docs")
    print(f" 模型:   {model}")
    print("=" * 60)

    uvicorn.run(
        "stream.main:app",
        host=host,
        port=port,
        reload=args.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
