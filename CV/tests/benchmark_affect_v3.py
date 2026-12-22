#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
py-feat 性能基准 v3 —— 在 0.6.2 上找最优配置

关键测试：
    - emotion_model 从 resmasknet → svm（大幅减小模型）
    - 各种 au_model / identity_model 组合
    - 降采样 + GPU 叠加

用法：
    cd /d "E:\...\Assistant\CV"
    python tests/benchmark_affect_v3.py
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2
import numpy as np


DEFAULT_IMAGE = r"<USERPROFILE>\Pictures\Download_Images\02_Mature_Lady_58P_2.jpg"


def resize_short_side(frame, target=480):
    h, w = frame.shape[:2]
    if max(h, w) <= target:
        return frame
    scale = target / max(h, w)
    return cv2.resize(frame, (int(w * scale), int(h * scale)),
                      interpolation=cv2.INTER_AREA)


def time_call(fn, repeat=3):
    times = []
    last = None
    for _ in range(repeat):
        t0 = time.time()
        last = fn()
        times.append((time.time() - t0) * 1000)
    return min(times), sum(times) / len(times), last


def benchmark(name, kwargs, img, tmp_file):
    print()
    print(f"--- {name} ---")
    print(f"    kwargs: {kwargs}")
    print(f"    输入: {img.shape[1]}x{img.shape[0]}")

    try:
        from feat import Detector
        detector = Detector(**kwargs)
    except Exception as e:
        print(f"     加载失败: {type(e).__name__}: {e}")
        return None

    cv2.imwrite(str(tmp_file), img, [cv2.IMWRITE_JPEG_QUALITY, 90])

    # 预热
    try:
        detector.detect_image(str(tmp_file))
    except Exception as e:
        print(f"     预热失败: {type(e).__name__}: {e}")
        return None

    try:
        best, avg, fex = time_call(
            lambda: detector.detect_image(str(tmp_file)),
            repeat=3,
        )
    except Exception as e:
        print(f"     推理失败: {type(e).__name__}: {e}")
        return None

    n_faces = len(fex) if hasattr(fex, "__len__") else 0
    has_au = hasattr(fex, "aus") and fex.aus is not None

    print(f"    最短: {best:.0f} ms   平均: {avg:.0f} ms   "
          f"人脸: {n_faces}  AU: {has_au}")

    return {
        "name": name,
        "kwargs": kwargs,
        "size": f"{img.shape[1]}x{img.shape[0]}",
        "best_ms": best,
        "avg_ms": avg,
        "n_faces": n_faces,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    args = parser.parse_args()

    img = cv2.imread(args.image)
    if img is None:
        print(f"[错误] 无法读取 {args.image}")
        return

    print("=" * 78)
    print(" py-feat 性能基准 v3（0.6.2 最优配置探索）")
    print("=" * 78)
    print(f" 图片: {Path(args.image).name}  ({img.shape[1]}x{img.shape[0]})")

    tmp = Path(__file__).resolve().parent.parent / "data" / "tmp" / "_bench_v3.jpg"
    tmp.parent.mkdir(parents=True, exist_ok=True)

    img_480 = resize_short_side(img, 480)
    img_320 = resize_short_side(img, 320)

    results = []

    # ---------- 基线 ----------
    results.append(benchmark(
        "A. 默认全模型",
        {"device": "cpu"},
        img, tmp,
    ))

    # ---------- 只换 emotion_model=svm ----------
    results.append(benchmark(
        "B. emotion=svm",
        {"device": "cpu", "emotion_model": "svm"},
        img, tmp,
    ))

    # ---------- B + au=svm ----------
    results.append(benchmark(
        "C. emotion=svm + au=svm",
        {"device": "cpu", "emotion_model": "svm", "au_model": "svm"},
        img, tmp,
    ))

    # ---------- B + 降采样 ----------
    results.append(benchmark(
        "D. emotion=svm + resize480",
        {"device": "cpu", "emotion_model": "svm"},
        img_480, tmp,
    ))

    results.append(benchmark(
        "E. emotion=svm + resize320",
        {"device": "cpu", "emotion_model": "svm"},
        img_320, tmp,
    ))

    # ---------- B + GPU ----------
    try:
        import torch
        if torch.cuda.is_available():
            results.append(benchmark(
                "F. emotion=svm + GPU",
                {"device": "cuda", "emotion_model": "svm"},
                img, tmp,
            ))
            results.append(benchmark(
                "G. emotion=svm + GPU + resize480",
                {"device": "cuda", "emotion_model": "svm"},
                img_480, tmp,
            ))
    except Exception:
        pass

    # ---------- 尝试关 identity_model ----------
    # 0.6.2 可能不支持 None，试一个不存在的名字看报错信息
    results.append(benchmark(
        "H. identity=arcface（试轻量替代）",
        {"device": "cpu", "emotion_model": "svm", "identity_model": "arcface"},
        img, tmp,
    ))

    # ---------- 汇总 ----------
    print()
    print("=" * 78)
    print(" 汇总（按最短耗时排序）")
    print("=" * 78)
    valid = [r for r in results if r is not None]
    valid.sort(key=lambda x: x["best_ms"])

    print(f" {'配置':<40s} {'输入':<12s} {'最短(ms)':<10s} {'平均(ms)':<10s}")
    print("-" * 78)
    for r in valid:
        print(f" {r['name']:<40s} {r['size']:<12s} "
              f"{r['best_ms']:<10.0f} {r['avg_ms']:<10.0f}")

    if valid:
        baseline = next((r for r in valid if r["name"].startswith("A.")), None)
        best = valid[0]
        if baseline:
            print()
            print(f" 基线: {baseline['best_ms']:.0f} ms")
            print(f" 最快: {best['name']} = {best['best_ms']:.0f} ms")
            print(f" 加速: {baseline['best_ms'] / best['best_ms']:.1f}x")
            for target, label in [(200, "5 FPS"), (500, "2 FPS"), (1000, "1 FPS")]:
                ok = best["best_ms"] <= target
                print(f" 是否达到 {label} ({target}ms): "
                      f"{'' if ok else ''}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")