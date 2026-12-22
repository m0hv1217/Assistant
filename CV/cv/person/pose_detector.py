"""YOLO 姿态检测封装（骨架图兼容 controlnet-openpose）"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np

from cv.config import CVConfig, load_config


# YOLOv8-pose 的 COCO 17 关键点顺序
COCO_KEYPOINT_NAMES = [
    "nose",
    "left_eye", "right_eye",
    "left_ear", "right_ear",
    "left_shoulder", "right_shoulder",
    "left_elbow", "right_elbow",
    "left_wrist", "right_wrist",
    "left_hip", "right_hip",
    "left_knee", "right_knee",
    "left_ankle", "right_ankle",
]

# 骨架边（OpenPose 风格）
SKELETON_EDGES = [
    (0, 1), (0, 2), (1, 3), (2, 4),           # 头
    (5, 6),                                     # 肩
    (5, 7), (7, 9),                             # 左臂
    (6, 8), (8, 10),                            # 右臂
    (5, 11), (6, 12), (11, 12),                 # 躯干
    (11, 13), (13, 15),                         # 左腿
    (12, 14), (14, 16),                         # 右腿
]

# 彩色版本（可视化叠加用）——BGR
EDGE_COLORS_BGR = [
    (0, 215, 255), (0, 215, 255), (0, 215, 255), (0, 215, 255),
    (255, 128, 0),
    (0, 255, 0), (0, 255, 0),
    (0, 128, 255), (0, 128, 255),
    (255, 128, 0), (255, 128, 0), (255, 128, 0),
    (0, 255, 0), (0, 255, 0),
    (0, 128, 255), (0, 128, 255),
]


@dataclass
class PoseResult:
    bbox: tuple[int, int, int, int]
    keypoints: np.ndarray  # (17, 3)：x, y, conf
    confidence: float


class YoloPoseDetector:
    """YOLO 姿态检测器"""

    # 关节最小可见置信度（低于此不画）
    KP_CONF_THRESHOLD = 0.3

    def __init__(self, config: Optional[CVConfig] = None):
        self.cfg = config or load_config()
        self._model = None
        self._device = "cpu"
        self._init_model()

    def _init_model(self):
        try:
            from ultralytics import YOLO
        except ImportError:
            raise RuntimeError("未安装 ultralytics")

        # 优先用 yolo26m-pose.pt，退而用 yolov8m-pose.pt
        model_name = getattr(self.cfg.pose, "model", "yolo26m-pose.pt")
        model_path = self.cfg.yolo_dir / model_name
        if not model_path.exists():
            # 备选
            for alt in ("yolo26m-pose.pt", "yolov8m-pose.pt", "yolo11n-pose.pt"):
                p = self.cfg.yolo_dir / alt
                if p.exists():
                    model_path = p
                    break
            else:
                raise FileNotFoundError(f"姿态模型不存在: {model_path}")

        print(f"[Pose] 加载模型: {model_path}")
        self._model = YOLO(str(model_path))

        try:
            import torch
            if getattr(self.cfg.pose, "device", "cpu").startswith("cuda") \
                    and torch.cuda.is_available():
                self._device = self.cfg.pose.device
        except ImportError:
            pass
        print(f"[Pose] 使用设备: {self._device}")

    def detect(self, image_bgr: np.ndarray) -> list[PoseResult]:
        if image_bgr is None or image_bgr.size == 0:
            return []

        conf = getattr(self.cfg.pose, "conf", 0.5)
        results = self._model.predict(
            source=image_bgr,
            conf=conf,
            device=self._device,
            verbose=False,
        )

        poses: list[PoseResult] = []
        for r in results:
            if r.keypoints is None:
                continue
            kps_all = r.keypoints.data.cpu().numpy()   # (N, 17, 3)
            if r.boxes is not None:
                xyxy = r.boxes.xyxy.cpu().numpy()
                confs = r.boxes.conf.cpu().numpy()
            else:
                xyxy = np.zeros((kps_all.shape[0], 4))
                confs = np.zeros(kps_all.shape[0])

            for i in range(kps_all.shape[0]):
                x1, y1, x2, y2 = [int(v) for v in xyxy[i]]
                poses.append(PoseResult(
                    bbox=(x1, y1, x2, y2),
                    keypoints=kps_all[i],
                    confidence=float(confs[i]),
                ))
        return poses

    # ========================================================
    # 绘制
    # ========================================================

    def draw_overlay(self, image_bgr: np.ndarray,
                     poses: list[PoseResult]) -> np.ndarray:
        """在 BGR 图上叠加彩色骨架（可视化）"""
        vis = image_bgr.copy()
        for p in poses:
            self._draw_one_skeleton(vis, p.keypoints, colored=True)
            # 人体框
            x1, y1, x2, y2 = p.bbox
            cv2.rectangle(vis, (x1, y1), (x2, y2), (255, 150, 0), 1)
            tag = f"{p.confidence:.2f}"
            cv2.putText(vis, tag, (x1 + 4, y1 + 16),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        (255, 255, 255), 1)
        return vis

    def draw_skeleton_only(self, image_shape: tuple[int, int],
                           poses: list[PoseResult],
                           bg_color: tuple = (0, 0, 0),
                           fg_color: tuple = (255, 255, 255),
                           line_thickness: int = 4,
                           dot_radius: int = 5) -> np.ndarray:
        """
        生成纯骨架图（黑底白骨架）。

        直接兼容 controlnet-openpose 使用。
        """
        h, w = image_shape[:2]
        canvas = np.full((h, w, 3), bg_color, dtype=np.uint8)

        for p in poses:
            self._draw_one_skeleton(
                canvas, p.keypoints, colored=False,
                fg_color=fg_color,
                line_thickness=line_thickness,
                dot_radius=dot_radius,
            )
        return canvas

    def _draw_one_skeleton(self, canvas: np.ndarray,
                           kps: np.ndarray,
                           colored: bool = True,
                           fg_color: tuple = (255, 255, 255),
                           line_thickness: int = 4,
                           dot_radius: int = 5):
        """在 canvas 上绘制一个人的骨架"""
        n = kps.shape[0]

        for i, (a, b) in enumerate(SKELETON_EDGES):
            if a >= n or b >= n:
                continue
            xa, ya, ca = kps[a]
            xb, yb, cb = kps[b]
            if ca < self.KP_CONF_THRESHOLD or cb < self.KP_CONF_THRESHOLD:
                continue

            color = EDGE_COLORS_BGR[i % len(EDGE_COLORS_BGR)] if colored \
                else fg_color
            cv2.line(canvas,
                     (int(xa), int(ya)), (int(xb), int(yb)),
                     color, line_thickness, cv2.LINE_AA)

        for i in range(n):
            x, y, c = kps[i]
            if c < self.KP_CONF_THRESHOLD:
                continue
            color = fg_color if not colored else (255, 255, 255)
            cv2.circle(canvas, (int(x), int(y)), dot_radius,
                       color, -1, cv2.LINE_AA)