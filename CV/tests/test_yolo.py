"""单独验证 YOLO 人体检测"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2

from cv.config import load_config
from cv.person.yolo_detector import YoloPersonDetector


def main():
    if len(sys.argv) < 2:
        print("用法: python tests/test_yolo.py <图片路径>")
        return

    cfg = load_config()
    print(f"[配置] model={cfg.yolo.model}  device={cfg.yolo.device}  "
          f"conf={cfg.yolo.conf}  classes={cfg.yolo.classes}")

    det = YoloPersonDetector(cfg)
    img_path = sys.argv[1]
    img = cv2.imread(img_path)
    if img is None:
        print(f"[错误] 无法读取: {img_path}")
        return

    print(f"[图片] {img.shape[1]}x{img.shape[0]}")
    boxes = det.detect(img)
    print(f"[结果] 检测到 {len(boxes)} 个人体")
    for i, b in enumerate(boxes):
        print(f"  [{i}] bbox={b.bbox}  conf={b.confidence:.3f}")

    # 可视化
    vis = img.copy()
    for b in boxes:
        x1, y1, x2, y2 = b.bbox
        cv2.rectangle(vis, (x1, y1), (x2, y2), (255, 150, 0), 2)
        cv2.putText(vis, f"P{b.person_id+1} {b.confidence:.2f}",
                    (x1, y1 - 8), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (255, 150, 0), 2)

    out = Path(img_path).with_name(Path(img_path).stem + "_yolo.jpg")
    cv2.imwrite(str(out), vis)
    print(f"[输出] {out}")

    try:
        cv2.imshow("YOLO", vis)
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    except Exception:
        pass


if __name__ == "__main__":
    main()