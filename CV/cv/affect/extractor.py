#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AffectExtractor —— py-feat 封装

职责：
    输入：BGR 帧 + 可选的人脸 bbox
    输出：VisualStateVector

性能策略：
    1. emotion_model 用轻量的 "svm"（不用 526MB 的 resmasknet）
    2. 输入自动降采样到 480px 长边（大幅减少推理时间）
    3. 支持 device="cpu" / "cuda"
    4. py-feat 只接受文件路径：内部用固定临时文件传递帧

用法：
    ext = AffectExtractor(device="cpu", emotion_model="svm", use_resize=True)
    v = ext.extract(frame, bbox=(x1,y1,x2,y2), person_name="张三")
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import numpy as np

from cv.config import CVConfig, load_config
from cv.affect.vector import (
    AU_COLUMNS,
    AU_FIELD_MAP,
    VisualStateVector,
    empty_vector,
)


class AffectExtractor:
    """py-feat 封装：从一帧图像提取 VisualStateVector"""

    def __init__(self, config: Optional[CVConfig] = None,
                 enabled: bool = True,
                 device: str = "cpu",
                 emotion_model: str = "svm",
                 use_resize: bool = True,
                 max_side: int = 480):
        self.cfg = config or load_config()
        self.enabled = enabled
        self.device = device
        self.emotion_model = emotion_model
        self.use_resize = use_resize
        self.max_side = max_side
        self._detector = None
        self._init_failed = False

        # 临时文件（py-feat 只接受路径）→ data/cv_data/cache/tmp（可被 clean_cache 清理）
        from ..config import CV_DATA_DIR
        self._tmp_dir = CV_DATA_DIR / "cache" / "tmp"
        self._tmp_dir.mkdir(parents=True, exist_ok=True)
        self._tmp_file = self._tmp_dir / "_affect_frame.jpg"

        # 统计
        self.total_frames = 0
        self.total_faces = 0
        self.total_failures = 0
        self.total_ms = 0.0

    # ========================================================
    # 初始化
    # ========================================================

    def _init_detector(self):
        """惰性加载 py-feat Detector"""
        if self._detector is not None or self._init_failed:
            return

        try:
            from feat import Detector
        except ImportError as e:
            print(f"[AffectExtractor] py-feat 未安装: {e}")
            self._init_failed = True
            return

        print(f"[AffectExtractor] 加载 py-feat "
              f"(device={self.device}, emotion={self.emotion_model}, "
              f"resize={self.use_resize})...")
        try:
            kwargs = {
                "device": self.device,
                "emotion_model": self.emotion_model,
            }
            try:
                self._detector = Detector(**kwargs)
            except TypeError:
                # 旧版不支持这些参数
                self._detector = Detector()
            print(f"[AffectExtractor] Detector 加载成功")
        except Exception as e:
            print(f"[AffectExtractor] Detector 加载失败: "
                  f"{type(e).__name__}: {e}")
            self._init_failed = True

    # ========================================================
    # 主接口
    # ========================================================

    def extract(self, frame: np.ndarray,
                bbox: Optional[tuple] = None,
                person_name: Optional[str] = None,
                frame_id: int = 0) -> VisualStateVector:
        """
        从一帧 BGR 图像提取视觉状态向量。

        参数：
            frame:       BGR numpy 数组
            bbox:        可选，InsightFace 检测的人脸框 (x1, y1, x2, y2)
                         用于在多人场景中指定关注哪张脸
            person_name: 可选，绑定人名
            frame_id:    帧编号

        返回：
            VisualStateVector，失败时返回空向量
        """
        ts = time.time()

        if not self.enabled or self._init_failed:
            return empty_vector(frame_id=frame_id, timestamp=ts)

        self._init_detector()
        if self._detector is None:
            return empty_vector(frame_id=frame_id, timestamp=ts)

        if frame is None or frame.size == 0:
            return empty_vector(frame_id=frame_id, timestamp=ts)

        self.total_frames += 1

        import cv2

        # ---- 可选降采样 ----
        if self.use_resize:
            h, w = frame.shape[:2]
            long_side = max(h, w)
            if long_side > self.max_side:
                scale = self.max_side / long_side
                frame = cv2.resize(frame,
                                   (int(w * scale), int(h * scale)),
                                   interpolation=cv2.INTER_AREA)

        # ---- 写临时文件（py-feat 只接受路径） ----
        try:
            ok = cv2.imwrite(str(self._tmp_file), frame,
                             [cv2.IMWRITE_JPEG_QUALITY, 90])
            if not ok:
                print(f"[AffectExtractor] 临时文件写入失败")
                return empty_vector(frame_id=frame_id, timestamp=ts)
        except Exception as e:
            print(f"[AffectExtractor] 临时文件异常: {e}")
            return empty_vector(frame_id=frame_id, timestamp=ts)

        # ---- 推理 ----
        try:
            t0 = time.time()
            fex = self._detector.detect_image(str(self._tmp_file))
            elapsed_ms = (time.time() - t0) * 1000
            self.total_ms += elapsed_ms
        except Exception as e:
            self.total_failures += 1
            print(f"[AffectExtractor] 推理失败: {type(e).__name__}: {e}")
            return empty_vector(frame_id=frame_id, timestamp=ts)

        # ---- 检查是否有脸 ----
        n_faces = 0
        try:
            n_faces = len(fex)
        except Exception:
            pass

        if n_faces == 0:
            return empty_vector(frame_id=frame_id, timestamp=ts)

        # ---- 选脸 ----
        idx = self._select_face(fex, bbox)
        if idx is None:
            return empty_vector(frame_id=frame_id, timestamp=ts)

        # ---- 映射 ----
        try:
            v = self._build_vector(fex, idx,
                                   frame_id=frame_id,
                                   person_name=person_name,
                                   timestamp=ts)
            v.compute_derived()
            self.total_faces += 1
            return v
        except Exception as e:
            self.total_failures += 1
            print(f"[AffectExtractor] 映射失败: {type(e).__name__}: {e}")
            return empty_vector(frame_id=frame_id, timestamp=ts)

    # ========================================================
    # 内部：选择目标人脸
    # ========================================================

    def _select_face(self, fex, bbox: Optional[tuple]) -> Optional[int]:
        """在 fex 里选一张脸。
        有 bbox 时按 IoU 匹配；否则取面积最大的一张。
        """
        try:
            boxes = fex.faceboxes.values if hasattr(fex.faceboxes, "values") \
                else np.asarray(fex.faceboxes)
        except Exception:
            return 0

        if len(boxes) == 0:
            return None
        if len(boxes) == 1:
            return 0

        # 统一转成 [x1, y1, x2, y2]
        xyxy = [_xywh_to_xyxy(b) for b in boxes]

        if bbox is not None:
            best_idx, best_iou = 0, -1.0
            for i, fb in enumerate(xyxy):
                iou = _iou(bbox, fb)
                if iou > best_iou:
                    best_iou = iou
                    best_idx = i
            return best_idx
        else:
            areas = [(b[2] - b[0]) * (b[3] - b[1]) for b in xyxy]
            return int(np.argmax(areas))

    # ========================================================
    # 内部：从 fex 构造 Vector
    # ========================================================

    def _build_vector(self, fex, idx: int,
                      frame_id: int,
                      person_name: Optional[str],
                      timestamp: float) -> VisualStateVector:
        v = VisualStateVector(
            timestamp=timestamp,
            frame_id=frame_id,
            person_name=person_name,
        )

        # ---- 20 AU ----
        try:
            aus = fex.aus.values if hasattr(fex.aus, "values") else np.asarray(fex.aus)
            row = aus[idx] if aus.ndim > 1 else aus
            au_columns = list(fex.aus.columns)
            for i, col in enumerate(au_columns):
                field = AU_FIELD_MAP.get(col)
                if field is not None and i < len(row):
                    setattr(v, field, float(row[i]))
        except Exception as e:
            print(f"[AffectExtractor] AU 映射失败: {e}")

        # ---- 3 头部姿态 ----
        try:
            poses = None
            if hasattr(fex, "poses") and fex.poses is not None:
                poses = fex.poses
            elif hasattr(fex, "facepose") and fex.facepose is not None:
                poses = fex.facepose

            if poses is not None:
                arr = poses.values if hasattr(poses, "values") else np.asarray(poses)
                row = arr[idx] if arr.ndim > 1 else arr
                if len(row) >= 3:
                    v.head_pitch = float(row[0])
                    v.head_roll = float(row[1])
                    v.head_yaw = float(row[2])
        except Exception as e:
            print(f"[AffectExtractor] 头部姿态映射失败: {e}")

        # ---- 人脸框（py-feat 输出 [X, Y, W, H]）----
        try:
            boxes = fex.faceboxes.values if hasattr(fex.faceboxes, "values") \
                else np.asarray(fex.faceboxes)
            if len(boxes) > idx:
                v.face_bbox = _xywh_to_xyxy(boxes[idx])
        except Exception:
            pass

        # ---- 检测置信度 ----
        try:
            if hasattr(fex, "FaceScore"):
                scores = fex.FaceScore.values if hasattr(fex.FaceScore, "values") \
                    else np.asarray(fex.FaceScore)
                if len(scores) > idx:
                    v.det_score = float(scores[idx])
        except Exception:
            pass

        return v

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_frames) if self.total_frames > 0 else 0.0
        return {
            "enabled": self.enabled,
            "device": self.device,
            "emotion_model": self.emotion_model,
            "use_resize": self.use_resize,
            "max_side": self.max_side,
            "init_failed": self._init_failed,
            "loaded": self._detector is not None,
            "total_frames": self.total_frames,
            "total_faces": self.total_faces,
            "total_failures": self.total_failures,
            "avg_ms": round(avg_ms, 2),
        }

    def reset_stats(self):
        self.total_frames = 0
        self.total_faces = 0
        self.total_failures = 0
        self.total_ms = 0.0


# ============================================================
# 工具
# ============================================================

def _xywh_to_xyxy(box) -> tuple[int, int, int, int]:
    """py-feat 的 [X, Y, W, H] → [x1, y1, x2, y2]"""
    x, y, w, h = float(box[0]), float(box[1]), float(box[2]), float(box[3])
    return (int(x), int(y), int(x + w), int(y + h))


def _iou(a: tuple, b: tuple) -> float:
    """两个 bbox 的 IoU（输入格式 [x1, y1, x2, y2]）"""
    ax1, ay1, ax2, ay2 = a[:4]
    bx1, by1, bx2, by2 = b[:4]
    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0, ax2 - ax1) * max(0, ay2 - ay1)
    area_b = max(0, bx2 - bx1) * max(0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0