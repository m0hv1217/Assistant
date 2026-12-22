# -*- coding: utf-8 -*-
"""启动器入口：起本地服务并自动打开浏览器。

用法：
    python launcher/run_launcher.py           # 端口 8090，自动开浏览器
    python launcher/run_launcher.py --no-open # 不自动开
    python launcher/run_launcher.py --port 8091
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser(description="Assistant 启动器")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()

    url = f"http://{args.host}:{args.port}/"
    if not args.no_open:
        def _open():
            time.sleep(1.2)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    import uvicorn

    print("=" * 62)
    print(" 家庭助手 · 启动设置")
    print(f" 页面: {url}")
    print(" 关闭这个窗口即停止启动器（已启动的服务不受影响）")
    print("=" * 62)
    uvicorn.run("launcher.server:app", host=args.host, port=args.port,
                log_level="warning")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[启动器] 已退出")
