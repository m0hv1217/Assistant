"""诊断脚本：为什么检测不到脸"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2
import numpy as np

from cv.config import load_config
from cv.face.detector import FaceDetector


def main():
    img_path = sys.argv[1] if len(sys.argv) > 1 else r"<USERPROFILE>\Pictures\t4.png"

    # 1. 读图并打印基本信息
    img = cv2.imread(img_path, cv2.IMREAD_COLOR)
    if img is None:
        print(f"[错误] 无法读取图片: {img_path}")
        return
    h, w = img.shape[:2]
    print(f"[图片] 路径: {img_path}")
    print(f"[图片] 尺寸: {w} x {h}  (shape={img.shape})")
    print(f"[图片] 通道均值: {img.mean(axis=(0,1))}")
    print(f"[图片] dtype: {img.dtype}, min={img.min()}, max={img.max()}")

    # 2. 加载模型（使用不同 det_size 测试）
    cfg = load_config()

    for det_size in [(640, 640), (1024, 1024), (1280, 1280)]:
        print(f"\n--- 测试 det_size={det_size} ---")
        cfg.face.det_size = det_size
        det = FaceDetector(cfg)
        faces = det.detect(img)
        print(f"  结果: 检测到 {len(faces)} 张人脸")
        for i, f in enumerate(faces):
            print(f"    [{i}] bbox={f.bbox}  det={f.det_score:.3f}  "
                  f"{f.gender} {f.age}y")

        # 直接调用 insightface 原始接口看更细的信息
        raw = det._app.get(img)
        print(f"  insightface 原始返回: {len(raw)} 个")
        for i, f in enumerate(raw):
            print(f"    [{i}] bbox={f.bbox}  det_score={f.det_score:.3f}  "
                  f"kps={getattr(f, 'kps', None) is not None}")


if __name__ == "__main__":
    main()