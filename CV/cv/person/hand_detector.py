"""MediaPipe Hands 手部检测封装"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import cv2
import mediapipe as mp
import numpy as np

# MediaPipe Hands 的 21 个手部关键点索引
# https://developers.google.com/edge/mediapipe/solutions/vision/hand_landmarker
HAND_KEYPOINT_NAMES = [
    "wrist", "thumb_cmc", "thumb_mcp", "thumb_ip", "thumb_tip",
    "index_finger_mcp", "index_finger_pip", "index_finger_dip", "index_finger_tip",
    "middle_finger_mcp", "middle_finger_pip", "middle_finger_dip", "middle_finger_tip",
    "ring_finger_mcp", "ring_finger_pip", "ring_finger_dip", "ring_finger_tip",
    "pinky_mcp", "pinky_pip", "pinky_dip", "pinky_tip",
]

# 手部骨架连接（用于绘制）
HAND_CONNECTIONS = [
    (0, 1), (1, 2), (2, 3), (3, 4),           # 拇指
    (0, 5), (5, 6), (6, 7), (7, 8),           # 食指
    (5, 9), (9, 10), (10, 11), (11, 12),      # 中指
    (9, 13), (13, 14), (14, 15), (15, 16),    # 无名指
    (13, 17), (17, 18), (18, 19), (19, 20),   # 小指
    (0, 17),                                   # 手掌
]

# 每根手指的颜色（BGR）
FINGER_COLORS = [
    (0, 215, 255),   # 拇指 - 黄
    (0, 255, 0),     # 食指 - 绿
    (255, 128, 0),   # 中指 - 橙
    (0, 128, 255),   # 无名指 - 蓝
    (255, 0, 128),   # 小指 - 紫
]


@dataclass
class HandResult:
    """单只手的检测结果"""
    landmarks: np.ndarray      # (21, 3)：x, y, z（归一化坐标，z 为相对深度）
    handedness: str            # "Left" | "Right"
    confidence: float


class MediaPipeHandDetector:
    """MediaPipe Hands 手部关键点检测器"""

    def __init__(self,
                 max_num_hands: int = 2,
                 min_detection_confidence: float = 0.5,
                 min_tracking_confidence: float = 0.5,
                 model_complexity: int = 0):
        """
        参数：
            max_num_hands:              最多检测几只手
            min_detection_confidence:   检测置信度阈值
            min_tracking_confidence:    跟踪置信度阈值
            model_complexity:           模型复杂度（0=轻量最快，1=默认）
        """
        self._hands = mp.solutions.hands.Hands(
            static_image_mode=False,
            max_num_hands=max_num_hands,
            model_complexity=model_complexity,
            min_detection_confidence=min_detection_confidence,
            min_tracking_confidence=min_tracking_confidence,
        )
        print(f"[Hands] MediaPipe Hands 已初始化 "
              f"(max_hands={max_num_hands}, complexity={model_complexity})")

    def detect(self, image_bgr: np.ndarray) -> list[HandResult]:
        """检测图像中的手部关键点"""
        if image_bgr is None or image_bgr.size == 0:
            return []

        # MediaPipe 需要 RGB 输入
        image_rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)

        # 标记为只读，避免不必要的内存拷贝（性能优化）[reference:1]
        image_rgb.flags.writeable = False
        results = self._hands.process(image_rgb)
        image_rgb.flags.writeable = True

        out: list[HandResult] = []
        if results.multi_hand_landmarks:
            for i, hand_landmarks in enumerate(results.multi_hand_landmarks):
                landmarks = np.array([
                    [lm.x, lm.y, lm.z]
                    for lm in hand_landmarks.landmark
                ])

                handedness = "Unknown"
                confidence = 0.0
                if results.multi_handedness and i < len(results.multi_handedness):
                    classification = results.multi_handedness[i]
                    handedness = classification.classification[0].label
                    confidence = classification.classification[0].score

                out.append(HandResult(
                    landmarks=landmarks,
                    handedness=handedness,
                    confidence=confidence,
                ))
        return out

    # ========================================================
    # 绘制
    # ========================================================

    def draw_overlay(self, image_bgr: np.ndarray,
                     hands: list[HandResult]) -> np.ndarray:
        """在 BGR 图上叠加彩色手部骨架"""
        vis = image_bgr.copy()
        h, w = vis.shape[:2]

        for hand in hands:
            lm = hand.landmarks
            # 逐手指绘制（彩色）
            for finger_idx, color in enumerate(FINGER_COLORS):
                start = finger_idx * 4 + 1
                end = start + 4
                for j in range(start, min(end, 21)):
                    if j + 1 < 21:
                        x1, y1 = int(lm[j][0] * w), int(lm[j][1] * h)
                        x2, y2 = int(lm[j+1][0] * w), int(lm[j+1][1] * h)
                        cv2.line(vis, (x1, y1), (x2, y2), color, 3, cv2.LINE_AA)

            # 手掌连接
            x1, y1 = int(lm[0][0] * w), int(lm[0][1] * h)
            x2, y2 = int(lm[17][0] * w), int(lm[17][1] * h)
            cv2.line(vis, (x1, y1), (x2, y2), (200, 200, 200), 2, cv2.LINE_AA)

            # 关键点
            for j in range(21):
                x, y = int(lm[j][0] * w), int(lm[j][1] * h)
                cv2.circle(vis, (x, y), 4, (255, 255, 255), -1, cv2.LINE_AA)

            # 手腕标签（左右手）
            wx, wy = int(lm[0][0] * w), int(lm[0][1] * h)
            label = f"{hand.handedness} {hand.confidence:.2f}"
            cv2.putText(vis, label, (wx + 8, wy - 8),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        (255, 255, 255), 1, cv2.LINE_AA)

        return vis

    def draw_skeleton_only(self, image_shape: tuple[int, int],
                           hands: list[HandResult],
                           bg_color: tuple = (0, 0, 0),
                           fg_color: tuple = (255, 255, 255),
                           line_thickness: int = 3,
                           dot_radius: int = 4) -> np.ndarray:
        """
        生成纯手部骨架图（黑底白骨架）。

        可与人体骨架图叠加，或单独用于 controlnet 参考。
        """
        h, w = image_shape[:2]
        canvas = np.full((h, w, 3), bg_color, dtype=np.uint8)

        for hand in hands:
            lm = hand.landmarks
            # 绘制所有连接（统一颜色）
            for i, (a, b) in enumerate(HAND_CONNECTIONS):
                if a >= 21 or b >= 21:
                    continue
                xa, ya = int(lm[a][0] * w), int(lm[a][1] * h)
                xb, yb = int(lm[b][0] * w), int(lm[b][1] * h)
                cv2.line(canvas, (xa, ya), (xb, yb),
                         fg_color, line_thickness, cv2.LINE_AA)

            # 绘制关键点
            for j in range(21):
                x, y = int(lm[j][0] * w), int(lm[j][1] * h)
                cv2.circle(canvas, (x, y), dot_radius,
                           fg_color, -1, cv2.LINE_AA)

        return canvas

    def close(self):
        """释放资源"""
        if self._hands is not None:
            self._hands.close()
            self._hands = None