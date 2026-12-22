"""CachedAffectExtractor 测试（替代 AsyncAffectWorker）

用法：
    cd /d "E:\...\Assistant\CV"
    python tests/test_cached_affect.py --seconds 30
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2

from cv.affect.extractor import AffectExtractor
from cv.affect.cached_extractor import CachedAffectExtractor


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
    print(" CachedAffectExtractor 测试")
    print("=" * 78)
    print(f" 图片: {Path(args.image).name}")
    print(f" 时长: {args.seconds}s  |  间隔: {args.interval}s  |  设备: {args.device}")

    # 创建 extractor
    ext = AffectExtractor(
        device=args.device,
        emotion_model="svm",
        use_resize=True,
        max_side=480,
    )

    # 预热（主线程，避免首次推理阻塞主循环）
    print()
    print("[预热] 首次加载 py-feat...")
    t0 = time.time()
    _ = ext.extract(img, frame_id=-1, person_name="__warmup__")
    print(f"[预热] 完成，耗时 {time.time()-t0:.1f}s")

    # 包装成带缓存的
    cached = CachedAffectExtractor(ext, interval_sec=args.interval)

    # 主循环
    print(f"\n[模拟主循环] 5 FPS 持续 {args.seconds}s")
    print(f" {'t(s)':<8s} {'调用':<8s} {'推理':<8s} "
          f"{'命中':<8s} {'缓存龄':<10s} {'valence':<12s} {'arousal':<12s}")
    print("-" * 78)

    t0 = time.time()
    n_call = 0
    last_print = 0

    while time.time() - t0 < args.seconds:
        # 主循环每帧调用（内部自动判断是否推理）
        v = cached.extract(img, frame_id=n_call, person_name="测试")
        n_call += 1

        now = time.time() - t0
        if now - last_print >= 1.0:
            last_print = now
            s = cached.stats()
            print(f" {now:<8.1f} {n_call:<8d} {s['total_infers']:<8d} "
                  f"{s['total_cache_hits']:<8d} {s['cache_age']:<10.2f} "
                  f"{v.valence_estimate:<+12.3f} {v.arousal_estimate:<12.3f}")

        time.sleep(0.2)

    # 汇总
    print()
    print("=" * 78)
    s = cached.stats()
    print(f" 最终统计: {s}")
    print(f" 调用 {n_call} 次，推理 {s['total_infers']} 次，"
          f"缓存命中 {s['total_cache_hits']} 次（{s['cache_hit_rate']}%）")
    if s['total_infers'] > 0:
        print(f" 平均推理耗时: {s['avg_infer_ms']} ms")
    print("=" * 78)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")