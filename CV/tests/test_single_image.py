"""P0 验证脚本：单张图片人脸检测 + 识别 + 性别年龄

用法：
    cd CV
    python tests/test_single_image.py --image path/to/photo.jpg
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 让 cv 模块可导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2

from cv.config import load_config
from cv.face.detector import FaceDetector


def draw_and_show(image, faces, out_path: Path | None = None):
    vis = image.copy()
    for f in faces:
        x1, y1, x2, y2 = f.bbox
        color = (0, 255, 0) if f.is_live else (0, 0, 255)
        cv2.rectangle(vis, (x1, y1), (x2, y2), color, 2)
        tag = f"{f.gender} {f.age}y {f.det_score:.2f}"
        cv2.putText(vis, tag, (x1, max(20, y1 - 8)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
    if out_path:
        cv2.imwrite(str(out_path), vis)
        print(f"[输出] 已保存可视化: {out_path}")
    try:
        cv2.imshow("FaceDetector", vis)
        print("[提示] 按任意键关闭窗口")
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True, help="图片路径")
    parser.add_argument("--out", default=None, help="可视化输出路径（可选）")
    args = parser.parse_args()

    img_path = Path(args.image)
    if not img_path.exists():
        print(f"[错误] 图片不存在: {img_path}")
        sys.exit(1)

    cfg = load_config()
    print(f"[配置] face.model={cfg.face.model}, use_gpu={cfg.face.use_gpu}")
    print(f"[配置] liveness.enable={cfg.liveness.enable}")
    print(f"[路径] insightface_root={cfg.insightface_root}")

    det = FaceDetector(cfg)

    img = cv2.imread(str(img_path))
    if img is None:
        print(f"[错误] 无法读取图片: {img_path}")
        sys.exit(1)

    faces = det.detect(img)
    print(f"\n[结果] 检测到 {len(faces)} 张人脸")
    for i, f in enumerate(faces):
        print(f"  [{i}] bbox={f.bbox}  gender={f.gender}  age={f.age}  "
              f"det_score={f.det_score:.3f}  live={f.is_live}  "
              f"emb_shape={f.embedding.shape}")

    out = Path(args.out) if args.out else img_path.with_name(img_path.stem + "_vis.jpg")
    draw_and_show(img, faces, out_path=out)


if __name__ == "__main__":
    main()