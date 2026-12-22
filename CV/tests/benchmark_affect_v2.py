#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
py-feat 性能基准 v2 —— 关掉不需要的模型

基于 probe 结果，我们不需要：
    - emotion_model (resmasknet, 526MB)
    - identity_model (facenet, 107MB)

测试配置：
    A. 默认全模型（基线）
    B. 关 emotion + identity
    C. B + au=svm
    D. B + 降采样 480
    E. B + 降采样 480 + GPU
    F. 全关（emotion + identity + facepose）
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


def resize_short_side(frame, target=640):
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


def benchmark(name, detector_kwargs, img, tmp_file):
    print()
    print(f"--- {name} ---")
    print(f"    kwargs: {detector_kwargs}")
    print(f"    输入: {img.shape[1]}x{img.shape[0]}")

    try:
        from feat import Detector
        detector = Detector(**detector_kwargs)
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
    # 检查字段是否还在
    has_au = hasattr(fex, "aus") and fex.aus is not None
    has_pose = hasattr(fex, "poses") or hasattr(fex, "facepose")

    print(f"    最短: {best:.0f} ms   平均: {avg:.0f} ms   "
          f"人脸: {n_faces}  AU: {has_au}  pose: {has_pose}")

    return {
        "name": name,
        "kwargs": detector_kwargs,
        "size": f"{img.shape[1]}x{img.shape[0]}",
        "best_ms": best,
        "avg_ms": avg,
        "n_faces": n_faces,
        "has_au": has_au,
        "has_pose": has_pose,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    args = parser.parse_args()

    img_path = Path(args.image)
    if not img_path.exists():
        print(f"[错误] 图片不存在: {img_path}")
        return
    img = cv2.imread(str(img_path))
    if img is None:
        print("[错误] 无法读取")
        return

    print("=" * 78)
    print(" py-feat 性能基准 v2")
    print("=" * 78)
    print(f" 图片: {img_path.name}")
    print(f" 原始: {img.shape[1]}x{img.shape[0]}")

    tmp_file = Path(__file__).resolve().parent.parent / "data" / "tmp" / "_bench_v2.jpg"
    tmp_file.parent.mkdir(parents=True, exist_ok=True)

    img_480 = resize_short_side(img, 480)
    img_320 = resize_short_side(img, 320)

    results = []

    # ---------- A. 基线 ----------
    results.append(benchmark(
        "A. 默认全模型",
        {"device": "cpu"},
        img, tmp_file,
    ))

    # ---------- B. 关 emotion + identity ----------
    results.append(benchmark(
        "B. -emotion -identity",
        {"device": "cpu",
         "emotion_model": None,
         "identity_model": None},
        img, tmp_file,
    ))

    # ---------- C. B + svm ----------
    results.append(benchmark(
        "C. B + au=svm",
        {"device": "cpu",
         "emotion_model": None,
         "identity_model": None,
         "au_model": "svm"},
        img, tmp_file,
    ))

    # ---------- D. B + 降采样 480 ----------
    results.append(benchmark(
        "D. B + resize480",
        {"device": "cpu",
         "emotion_model": None,
         "identity_model": None},
        img_480, tmp_file,
    ))

    # ---------- E. D + GPU ----------
    try:
        import torch
        if torch.cuda.is_available():
            results.append(benchmark(
                "E. D + GPU",
                {"device": "cuda",
                 "emotion_model": None,
                 "identity_model": None},
                img_480, tmp_file,
            ))
    except Exception:
        pass

    # ---------- F. 全关（含 facepose） ----------
    results.append(benchmark(
        "F. -emotion -identity -facepose",
        {"device": "cpu",
         "emotion_model": None,
         "identity_model": None,
         "facepose_model": None},
        img, tmp_file,
    ))

    # ---------- G. 全关 + resize480 + GPU ----------
    try:
        import torch
        if torch.cuda.is_available():
            results.append(benchmark(
                "G. F + resize480 + GPU",
                {"device": "cuda",
                 "emotion_model": None,
                 "identity_model": None,
                 "facepose_model": None},
                img_480, tmp_file,
            ))
    except Exception:
        pass

    # ---------- H. resize 320 + B ----------
    results.append(benchmark(
        "H. B + resize320",
        {"device": "cpu",
         "emotion_model": None,
         "identity_model": None},
        img_320, tmp_file,
    ))

    # ---------- 汇总 ----------
    print()
    print("=" * 78)
    print(" 汇总（按最短耗时排序）")
    print("=" * 78)
    valid = [r for r in results if r is not None]
    valid.sort(key=lambda x: x["best_ms"])

    print(f" {'配置':<35s} {'输入':<12s} {'最短(ms)':<10s} {'平均(ms)':<10s} "
          f"{'AU':<5s} {'pose':<5s}")
    print("-" * 90)
    for r in valid:
        print(f" {r['name']:<35s} {r['size']:<12s} "
              f"{r['best_ms']:<10.0f} {r['avg_ms']:<10.0f} "
              f"{'' if r['has_au'] else '':<5s} "
              f"{'' if r['has_pose'] else '':<5s}")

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