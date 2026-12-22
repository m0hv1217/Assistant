"""异步 affect worker 测试（线程隔离版）

用法：
    cd /d "E:\...\Assistant\CV"
    python tests/test_async_affect.py --seconds 30 --interval 1.5
    python tests/test_async_affect.py --device cuda --seconds 20
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2

from cv.affect.extractor import AffectExtractor
from cv.affect.async_worker import AsyncAffectWorker


DEFAULT_IMAGE = r"<USERPROFILE>\Pictures\Download_Images\02_Mature_Lady_58P_2.jpg"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--interval", type=float, default=1.5)
    parser.add_argument("--device", default="cpu", choices=["cpu", "cuda"])
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    args = parser.parse_args()

    img = cv2.imread(args.image)
    if img is None:
        print(f"[错误] 无法读取 {args.image}")
        return

    print("=" * 78)
    print(" AsyncAffectWorker 测试（线程隔离版）")
    print("=" * 78)
    print(f" 图片: {Path(args.image).name}")
    print(f" 时长: {args.seconds}s  |  间隔: {args.interval}s  |  设备: {args.device}")

    # 主线程完全不碰 py-feat。
    # extractor 由 worker 在内部线程里创建。
    # warmup_frame 让 worker 在加载后主动预热。
    worker = AsyncAffectWorker(
        extractor_factory=lambda: AffectExtractor(
            device=args.device,
            emotion_model="svm",
            use_resize=True,
            max_side=480,
        ),
        interval_sec=args.interval,
        warmup_frame=img,
    )

    print()
    print("[启动] 工作线程开始加载 py-feat...")
    t0 = time.time()
    worker.start()
    if not worker.wait_ready(timeout=60.0):
        print("[错误] 工作线程未能就绪")
        return
    print(f"[启动] 就绪，耗时 {time.time() - t0:.1f}s")

    # 主循环
    print(f"\n[模拟主循环] 5 FPS 持续 {args.seconds}s")
    print(f" {'t(s)':<8s} {'submit':<8s} {'推理':<8s} "
          f"{'丢弃':<8s} {'valence':<12s} {'arousal':<12s}")
    print("-" * 78)

    t0 = time.time()
    n_submit = 0
    last_print = 0

    while time.time() - t0 < args.seconds:
        worker.submit(img, frame_id=n_submit, person_name="测试")
        n_submit += 1

        v = worker.latest()

        now = time.time() - t0
        if now - last_print >= 1.0:
            last_print = now
            s = worker.stats()
            print(f" {now:<8.1f} {n_submit:<8d} {s['total_infers']:<8d} "
                  f"{s['total_dropped']:<8d} "
                  f"{v.valence_estimate:<+12.3f} {v.arousal_estimate:<12.3f}")

        time.sleep(0.2)

    # 汇总
    print()
    print("=" * 78)
    s = worker.stats()
    print(f" 最终统计: {s}")
    print(f" 提交 {n_submit} 帧，实际推理 {s['total_infers']} 次，"
          f"丢弃 {s['total_dropped']} 帧")
    if s["total_infers"] > 0:
        print(f" 平均推理耗时: {s['avg_ms']} ms")
    print("=" * 78)

    worker.stop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")