"""启动 CV 服务

用法：
    cd CV
    python run_cv_service.py
    python run_cv_service.py --host 0.0.0.0 --port 8100
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 让 cv 模块可导入
sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn

from cv.config import load_config


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=None,
                        help="监听地址（默认从配置读）")
    parser.add_argument("--port", type=int, default=None,
                        help="监听端口（默认从配置读）")
    parser.add_argument("--reload", action="store_true",
                        help="开发模式：代码改动自动重启")
    args = parser.parse_args()

    cfg = load_config()
    host = args.host or cfg.api.host
    port = args.port or cfg.api.port

    print("=" * 60)
    print(f" CV 服务启动")
    print(f" 地址: http://{host}:{port}")
    print(f" 文档: http://{host}:{port}/docs")
    print("=" * 60)

    uvicorn.run(
        "cv.main:app",
        host=host,
        port=port,
        reload=args.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()