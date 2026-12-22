#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
py-feat 性能基准测试

测试不同配置下的推理耗时：
    A. 默认（resmasknet + 原图尺寸）
    B. 关掉不需要的模型（identity/emotion）
    C. 降采样输入
    D. au_model 换成轻量级
    E. GPU

用法：
    cd /d "E:\...\Assistant\CV"
    python tests/benchmark_affect.py
    python tests/benchmark_affect.py --image "C:\path\to\photo.jpg"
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
    new_size = (int(w * scale), int(h * scale))
    return cv2.resize(frame, new_size, interpolation=cv2.INTER_AREA)


def save_tmp(frame, path: Path):
    cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, 90])


def time_call(fn, repeat=3):
    """跑 repeat 次，返回 (最短, 平均)"""
    times = []
    last_result = None
    for _ in range(repeat):
        t0 = time.time()
        last_result = fn()
        times.append((time.time() - t0) * 1000)
    return min(times), sum(times) / len(times), last_result


def benchmark(config_name: str, detector_kwargs: dict,
              img_for_infer: np.ndarray, tmp_file: Path):
    """测试一个配置"""
    print()
    print(f"--- {config_name} ---")
    print(f"    Detector 参数: {detector_kwargs}")
    print(f"    输入尺寸: {img_for_infer.shape[1]}x{img_for_infer.shape[0]}")

    try:
        from feat import Detector
        detector = Detector(**detector_kwargs)
    except Exception as e:
        print(f"     加载失败: {type(e).__name__}: {e}")
        return None

    # 写临时文件
    save_tmp(img_for_infer, tmp_file)

    # 预热一次（第一次推理会触发内部编译）
    try:
        detector.detect_image(str(tmp_file))
    except Exception as e:
        print(f"     预热失败: {e}")
        return None

    # 正式测试
    def infer():
        return detector.detect_image(str(tmp_file))

    try:
        best, avg, fex = time_call(infer, repeat=3)
    except Exception as e:
        print(f"     推理失败: {e}")
        return None

    n_faces = len(fex) if hasattr(fex, "__len__") else 0
    print(f"    最短: {best:.0f} ms   平均: {avg:.0f} ms   人脸数: {n_faces}")

    return {
        "config": config_name,
        "kwargs": detector_kwargs,
        "size": f"{img_for_infer.shape[1]}x{img_for_infer.shape[0]}",
        "best_ms": best,
        "avg_ms": avg,
        "n_faces": n_faces,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()

    img_path = Path(args.image)
    if not img_path.exists():
        print(f"[错误] 图片不存在: {img_path}")
        return

    img = cv2.imread(str(img_path))
    if img is None:
        print(f"[错误] 无法读取")
        return

    print("=" * 78)
    print(" py-feat 性能基准")
    print("=" * 78)
    print(f" 图片: {img_path.name}")
    print(f" 原始: {img.shape[1]}x{img.shape[0]}")

    tmp_file = Path(__file__).resolve().parent.parent / "data" / "tmp" / "_bench.jpg"
    tmp_file.parent.mkdir(parents=True, exist_ok=True)

    # 各种输入尺寸
    img_640 = resize_short_side(img, 640)
    img_480 = resize_short_side(img, 480)
    img_320 = resize_short_side(img, 320)

    results = []

    # ---------- 基线：默认全模型 ----------
    results.append(benchmark(
        "A. 默认全模型（CPU，原图）",
        {"device": "cpu"},
        img, tmp_file,
    ))

    # ---------- 降采样 ----------
    results.append(benchmark(
        "B. 默认 + 降采样 640",
        {"device": "cpu"},
        img_640, tmp_file,
    ))
    results.append(benchmark(
        "C. 默认 + 降采样 480",
        {"device": "cpu"},
        img_480, tmp_file,
    ))
    results.append(benchmark(
        "D. 默认 + 降采样 320",
        {"device": "cpu"},
        img_320, tmp_file,
    ))

    # ---------- 轻量 AU ----------
    for au in ["xgb", "svm", "rf", "logistic"]:
        results.append(benchmark(
            f"E.{au} + 降采样 480",
            {"device": "cpu", "au_model": au},
            img_480, tmp_file,
        ))

    # ---------- GPU ----------
    try:
        import torch
        if torch.cuda.is_available():
            results.append(benchmark(
                "F. GPU + 降采样 480",
                {"device": "cuda"},
                img_480, tmp_file,
            ))
    except Exception:
        pass

    # ---------- 汇总 ----------
    print()
    print("=" * 78)
    print(" 汇总（按速度排序）")
    print("=" * 78)

    valid = [r for r in results if r is not None]
    valid.sort(key=lambda x: x["best_ms"])

    print(f" {'配置':<35s} {'输入':<12s} {'最短(ms)':<12s} {'平均(ms)':<12s}")
    print("-" * 78)
    for r in valid:
        print(f" {r['config']:<35s} {r['size']:<12s} "
              f"{r['best_ms']:<12.0f} {r['avg_ms']:<12.0f}")

    if valid:
        baseline = next((r for r in valid if r["config"].startswith("A.")), None)
        best = valid[0]
        if baseline:
            speedup = baseline["best_ms"] / best["best_ms"]
            print()
            print(f" 基线: {baseline['best_ms']:.0f} ms")
            print(f" 最快: {best['config']} = {best['best_ms']:.0f} ms")
            print(f" 加速: {speedup:.1f}x")
            print(f" 是否达到 5 FPS 要求 (200ms): "
                  f"{' 是' if best['best_ms'] <= 200 else ' 否'}")
            print(f" 是否达到 2 FPS 要求 (500ms): "
                  f"{' 是' if best['best_ms'] <= 500 else ' 否'}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")