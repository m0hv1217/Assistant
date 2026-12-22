"""测试 CV API 全套"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import requests


def check(r, expect=200):
    mark = "" if r.status_code == expect else ""
    print(f"    {mark} HTTP {r.status_code}")
    return r.status_code == expect


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8100")
    parser.add_argument("--image", required=True)
    parser.add_argument("--name", default="API_TEST_USER")
    parser.add_argument("--sse-sec", type=float, default=3.0,
                        help="SSE 订阅测试时长（秒）")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    img_path = Path(args.image)
    if not img_path.exists():
        print(f"[错误] 图片不存在: {img_path}")
        sys.exit(1)

    # 1. health
    print(f"\n[1] GET {base}/health")
    r = requests.get(f"{base}/health", timeout=5)
    check(r)
    print(f"    {r.json()}")

    # 2. stats
    print(f"\n[2] GET {base}/stats")
    r = requests.get(f"{base}/stats", timeout=5)
    check(r)
    d = r.json()
    print(f"    服务: {d.get('service')} v{d.get('version')}")
    print(f"    已注册: {d.get('registered_persons')}  "
          f"向量: {d.get('total_vectors')}  "
          f"YOLO: {d.get('yolo_enabled')}")

    # 3. recognize
    print(f"\n[3] POST {base}/recognize")
    with open(img_path, "rb") as f:
        r = requests.post(f"{base}/recognize",
                          files={"file": (img_path.name, f, "image/jpeg")},
                          timeout=60)
    check(r)
    if r.status_code == 200:
        d = r.json()
        print(f"    elapsed={d['elapsed_ms']:.1f}ms  "
              f"faces={len(d['faces'])}  persons={len(d['persons'])}")

    # 4. register
    print(f"\n[4] POST {base}/register  name={args.name}")
    with open(img_path, "rb") as f:
        r = requests.post(f"{base}/register",
                          files={"file": (img_path.name, f, "image/jpeg")},
                          data={"name": args.name},
                          timeout=60)
    check(r)
    if r.status_code == 200:
        d = r.json()
        print(f"    {d.get('message')}  样本={d.get('num_samples')}")

    # 5. persons
    print(f"\n[5] GET {base}/persons")
    r = requests.get(f"{base}/persons", timeout=5)
    check(r)
    if r.status_code == 200:
        d = r.json()
        print(f"    共 {d['count']} 人")
        for p in d["persons"]:
            g = {"M": "男", "F": "女"}.get(p["gender"], "?")
            print(f"      [{p['id']}] {p['name']:<20s} {g} {p['age']}岁  "
                  f"样本={p['num_samples']}")

    # 6. camera status
    print(f"\n[6] GET {base}/camera/status")
    r = requests.get(f"{base}/camera/status", timeout=5)
    check(r)
    print(f"    {r.json()}")

    # 7. snapshot
    print(f"\n[7] GET {base}/snapshot")
    r = requests.get(f"{base}/snapshot", timeout=5)
    if r.status_code == 200:
        print(f"     HTTP 200  {len(r.content)} bytes (jpeg)")
    else:
        print(f"     HTTP {r.status_code}（摄像头可能未启动）")

    # 8. SSE events
    print(f"\n[8] GET {base}/events  （订阅 {args.sse_sec}s）")
    try:
        with requests.get(f"{base}/events", stream=True, timeout=10) as r:
            check(r, 200)
            t0 = time.time()
            n = 0
            for line in r.iter_lines(decode_unicode=True):
                if time.time() - t0 > args.sse_sec:
                    break
                if line and line.startswith("data:"):
                    n += 1
                    if n <= 3:
                        print(f"    {line[:110]}")
            print(f"    {args.sse_sec}s 内收到 {n} 个事件")
    except Exception as e:
        print(f"    [错误] {e}")

    # 9. 清理
    print(f"\n[9] DELETE {base}/persons/{args.name}")
    r = requests.delete(f"{base}/persons/{args.name}", timeout=5)
    check(r)

    print("\n[完成]")


if __name__ == "__main__":
    main()