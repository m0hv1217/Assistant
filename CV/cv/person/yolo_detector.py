"""YOLO 人体检测封装"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from cv.config import CVConfig, load_config


@dataclass
class PersonBox:
    bbox: tuple[int, int, int, int]     # (x1, y1, x2, y2)
    confidence: float
    person_id: int = 0


class YoloPersonDetector:
    def __init__(self, config: Optional[CVConfig] = None):
        self.cfg = config or load_config()
        self._model = None
        self._device = "cpu"
        self._init_model()

    def _init_model(self):
        try:
            from ultralytics import YOLO
        except ImportError:
            print("[YOLO] 未安装 ultralytics，请先：pip install ultralytics")
            raise

        model_path = self.cfg.yolo_dir / self.cfg.yolo.model
        if not model_path.exists():
            print(f"[YOLO] [错误] 模型不存在: {model_path}")
            raise FileNotFoundError(model_path)

        print(f"[YOLO] 加载模型: {model_path}")
        self._model = YOLO(str(model_path))

        # 设备降级
        device = self.cfg.yolo.device
        try:
            import torch
            if device.startswith("cuda") and not torch.cuda.is_available():
                print("[YOLO] CUDA 不可用，降级到 CPU")
                device = "cpu"
        except ImportError:
            if device.startswith("cuda"):
                device = "cpu"
        self._device = device
        print(f"[YOLO] 使用设备: {self._device}  (classes={self.cfg.yolo.classes})")

    def detect(self, image_bgr: np.ndarray) -> list[PersonBox]:
        if image_bgr is None or image_bgr.size == 0:
            return []

        results = self._model.predict(
            source=image_bgr,
            conf=self.cfg.yolo.conf,
            classes=self.cfg.yolo.classes,
            device=self._device,
            verbose=False,
        )

        boxes: list[PersonBox] = []
        for r in results:
            if r.boxes is None:
                continue
            xyxy = r.boxes.xyxy.cpu().numpy()
            confs = r.boxes.conf.cpu().numpy()
            for b, c in zip(xyxy, confs):
                x1, y1, x2, y2 = [int(v) for v in b]
                boxes.append(PersonBox(
                    bbox=(x1, y1, x2, y2),
                    confidence=float(c),
                ))

        # 按面积从大到小排序
        boxes.sort(key=lambda p: (p.bbox[2] - p.bbox[0]) * (p.bbox[3] - p.bbox[1]),
                   reverse=True)
        for i, b in enumerate(boxes):
            b.person_id = i
        return boxes

    @property
    def device(self) -> str:
        return self._device