"""P3 实时摄像头：人脸识别 + 人体检测"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2
from PIL import Image, ImageDraw

from cv.face.service import FaceService
from cv.utils import draw_text_cn, _load_font


def draw_persons(frame, persons):
    """人体框：蓝色细线，左上角标注 P1/P2"""
    for p in persons:
        x1, y1, x2, y2 = p["bbox"]
        color = (255, 150, 0)  # BGR 蓝
        # 画细虚线框（用 4 段短线近似）
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 1)
        tag = f"P{p['person_id'] + 1}  {p['confidence']:.2f}"
        frame = draw_text_cn(frame, tag, (x1 + 4, y2 - 24),
                             font_size=16, color=(255, 255, 255),
                             bg_color=color, padding=3)
    return frame


def draw_faces(frame, faces):
    """人脸框：绿/橙/红三色"""
    for r in faces:
        x1, y1, x2, y2 = r["bbox"]

        if not r["is_live"]:
            color = (0, 0, 220)
        elif r["is_known"]:
            color = (0, 200, 0)
        else:
            color = (0, 140, 255)

        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)

        if r["is_known"]:
            line1 = f"{r['name']} ({r['similarity']:.2f})"
        else:
            line1 = f"陌生人 ({r['similarity']:.2f})"
        line2 = f"{r['gender']} {r['age']}岁"

        live_score = r.get("liveness_score")
        if live_score is not None:
            status = "PASS" if r["is_live"] else "FAIL"
            line3 = f"live: {live_score:.2f}  {status}"
        else:
            line3 = "live: N/A"

        f1 = _load_font(24)
        f2 = _load_font(18)
        f3 = _load_font(16)
        tmp = Image.new("RGB", (1, 1))
        d = ImageDraw.Draw(tmp)
        b1 = d.textbbox((0, 0), line1, font=f1)
        b2 = d.textbbox((0, 0), line2, font=f2)
        b3 = d.textbbox((0, 0), line3, font=f3)
        w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
        w2, h2 = b2[2] - b2[0], b2[3] - b2[1]
        w3, h3 = b3[2] - b3[0], b3[3] - b3[1]

        box_w = max(w1, w2, w3) + 16
        box_h = h1 + h2 + h3 + 20

        y_top = max(0, y1 - box_h)
        cv2.rectangle(frame, (x1, y_top), (x1 + box_w, y1), color, -1)

        ty = y_top + 6
        frame = draw_text_cn(frame, line1, (x1 + 8, ty),
                             font_size=24, color=(255, 255, 255))
        ty += h1 + 2
        frame = draw_text_cn(frame, line2, (x1 + 8, ty),
                             font_size=18, color=(255, 255, 255))
        ty += h2 + 2
        live_color = (255, 255, 255) if r["is_live"] else (100, 220, 255)
        frame = draw_text_cn(frame, line3, (x1 + 8, ty),
                             font_size=16, color=live_color)

    return frame


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--no-yolo", action="store_true",
                        help="禁用 YOLO 人体检测")
    args = parser.parse_args()

    print("[启动] 加载 FaceService...")
    svc = FaceService(enable_yolo=not args.no_yolo)
    print(f"[启动] 已注册 {len(svc.list_persons())} 人")
    print(f"[启动] YOLO: {'启用' if svc.yolo else '禁用'}")

    cap = cv2.VideoCapture(args.camera, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap = cv2.VideoCapture(args.camera)
    if not cap.isOpened():
        print(f"[错误] 无法打开摄像头 #{args.camera}")
        return
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    print(f"[摄像头] #{args.camera}  {args.width}x{args.height}")
    print("[操作] R = 重新加载人脸库  |  Q / ESC = 退出\n")

    fps, t_last = 0.0, time.time()
    n = 0
    while True:
        ret, frame = cap.read()
        if not ret:
            break

        result = svc.detect_all(frame)

        # 先画人体框（在底层）
        frame = draw_persons(frame, result["persons"])
        # 再画人脸框（在上层）
        frame = draw_faces(frame, result["faces"])

        # 状态栏
        n += 1
        if n % 10 == 0:
            now = time.time()
            fps = 10.0 / (now - t_last)
            t_last = now

        info = (f"FPS: {fps:.1f}  "
                f"faces: {len(result['faces'])}  "
                f"persons: {len(result['persons'])}  "
                f"DB: {len(svc.list_persons())}")
        cv2.putText(frame, info, (10, 30),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (50, 50, 50), 2)
        cv2.putText(frame, "R=reload  Q=quit",
                    (10, args.height - 15),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (50, 50, 50), 1)

        cv2.imshow("Face + Person", frame)
        key = cv2.waitKey(1) & 0xFF
        if key in (ord('q'), 27):
            break
        if key in (ord('r'), ord('R')):
            svc.reload()
            print("[重载] 人脸库已刷新")

    cap.release()
    cv2.destroyAllWindows()
    print("[结束]")


if __name__ == "__main__":
    main()