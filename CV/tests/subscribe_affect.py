"""订阅 CV SSE 事件，打印 affect 字段

用法：
    cd /d "E:\...\Assistant\CV"
    python tests/subscribe_affect.py
    python tests/subscribe_affect.py --seconds 30
"""
from __future__ import annotations

import argparse
import json
import time

import requests


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8100")
    parser.add_argument("--seconds", type=float, default=30.0)
    args = parser.parse_args()

    url = f"{args.url.rstrip('/')}/events"
    print("=" * 78)
    print(f" 订阅 {url}  持续 {args.seconds}s")
    print("=" * 78)
    print(f" {'timestamp':<20s} {'age':<8s} {'valence':<10s} "
          f"{'arousal':<10s} {'smile':<8s} {'brow':<8s}")
    print("-" * 78)

    t0 = time.time()
    total_frames = 0
    frames_with_affect = 0

    try:
        with requests.get(url, stream=True, timeout=args.seconds + 10) as r:
            print(f" 连接: HTTP {r.status_code}\n")
            for line in r.iter_lines(decode_unicode=True):
                if time.time() - t0 > args.seconds:
                    break
                if not line or not line.startswith("data:"):
                    continue

                try:
                    e = json.loads(line[5:])
                except Exception:
                    continue

                if e.get("type") != "frame":
                    continue

                total_frames += 1
                aff = e.get("affect")
                if aff:
                    frames_with_affect += 1
                    print(f" {e['timestamp']:<20s} "
                          f"{str(e['affect_age_sec']):<8s} "
                          f"{aff['valence_estimate']:+.2f}      "
                          f"{aff['arousal_estimate']:.2f}      "
                          f"{aff['smile_intensity']:.2f}     "
                          f"{aff['brow_tension']:.2f}")

    except KeyboardInterrupt:
        print("\n [中断]")

    print()
    print("=" * 78)
    print(f" 共收到 {total_frames} 帧，其中 {frames_with_affect} 帧带 affect")
    if total_frames > 0:
        print(f" affect 覆盖率: "
              f"{frames_with_affect/total_frames*100:.1f}%")
    print("=" * 78)


if __name__ == "__main__":
    main()