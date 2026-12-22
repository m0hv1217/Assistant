#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AffectExtractor 测试

用法：
    cd /d "E:\...\Assistant\CV"
    python tests/test_affect_extractor.py
    python tests/test_affect_extractor.py --image "C:\path\to\photo.jpg"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2

from cv.affect.extractor import AffectExtractor


DEFAULT_IMAGE = r"<USERPROFILE>\Pictures\Download_Images\02_Mature_Lady_58P_2.jpg"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--device", default="cpu", choices=["cpu", "cuda"])
    args = parser.parse_args()

    img_path = Path(args.image)
    if not img_path.exists():
        print(f"[错误] 图片不存在: {img_path}")
        return

    img = cv2.imread(str(img_path))
    if img is None:
        print(f"[错误] 无法读取图片")
        return

    print("=" * 78)
    print(" AffectExtractor 测试")
    print("=" * 78)
    print(f" 图片: {img_path.name}")
    print(f" 尺寸: {img.shape[1]}x{img.shape[0]}")

    # 加载
    t0 = time.time()
    ext = AffectExtractor()
    # 第一次 extract 会触发 py-feat 加载
    print(f"\n[1] 首次提取（含模型加载）...")
    v1 = ext.extract(img, frame_id=1, person_name="测试")
    t1 = time.time() - t0
    print(f"    耗时: {t1*1000:.0f} ms")

    # 第二次提取（模型已加载）
    print(f"\n[2] 第二次提取（模型已加载）...")
    t2_start = time.time()
    v2 = ext.extract(img, frame_id=2, person_name="测试")
    t2 = time.time() - t2_start
    print(f"    耗时: {t2*1000:.0f} ms")

    # 打印结果
    print(f"\n[3] 提取结果")
    print(f"    摘要: {v2.summary()}")
    print(f"    is_empty: {v2.is_empty()}")
    print(f"    det_score: {v2.det_score:.3f}")

    print(f"\n[4] 派生特征")
    print(f"    smile_intensity:  {v2.smile_intensity:.3f}")
    print(f"    brow_tension:     {v2.brow_tension:.3f}")
    print(f"    eye_openness:     {v2.eye_openness:.3f}")
    print(f"    mouth_openness:   {v2.mouth_openness:.3f}")

    print(f"\n[5] 复合推断")
    print(f"    valence:  {v2.valence_estimate:+.3f}")
    print(f"    arousal:  {v2.arousal_estimate:.3f}")

    print(f"\n[6] Top 5 AU")
    for code, val, name in v2.top_aus(5, threshold=0.2):
        print(f"    {code} ({name}): {val:.3f}")

    print(f"\n[7] 完整 JSON")
    print(json.dumps(v2.to_dict(include_au=False),
                     ensure_ascii=False, indent=2, default=str))

    print(f"\n[8] 统计")
    print(f"    {ext.stats()}")

    # 可视化：把 py-feat 的 bbox 画出来
    if v2.face_bbox is not None:
        vis = img.copy()
        x1, y1, x2, y2 = v2.face_bbox
        cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 200, 0), 3)
        # 写摘要
        label = f"v={v2.valence_estimate:+.2f} a={v2.arousal_estimate:.2f}"
        cv2.putText(vis, label, (x1, max(20, y1 - 12)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 200, 0), 2)
        out_path = img_path.with_name(img_path.stem + "_affect.jpg")
        cv2.imwrite(str(out_path), vis)
        print(f"\n[9] 可视化已保存: {out_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")