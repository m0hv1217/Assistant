"""YOLO 物体检测（COCO 80 类）"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np

from cv.config import CVConfig, load_config


# 简化版 COCO 中文名（常用类别）
COCO_CN_NAMES = {
    "person": "人", "bicycle": "自行车", "car": "汽车", "motorcycle": "摩托",
    "airplane": "飞机", "bus": "公交", "train": "火车", "truck": "卡车",
    "boat": "船", "traffic light": "红绿灯", "fire hydrant": "消防栓",
    "stop sign": "停止标志", "bench": "长椅", "bird": "鸟", "cat": "猫",
    "dog": "狗", "horse": "马", "sheep": "羊", "cow": "牛",
    "elephant": "象", "bear": "熊", "zebra": "斑马", "giraffe": "长颈鹿",
    "backpack": "背包", "umbrella": "伞", "handbag": "手提包", "tie": "领带",
    "suitcase": "行李箱", "bottle": "瓶子", "cup": "杯子", "fork": "叉",
    "knife": "刀", "spoon": "勺", "bowl": "碗", "banana": "香蕉",
    "apple": "苹果", "sandwich": "三明治", "orange": "橙子",
    "broccoli": "西兰花", "carrot": "胡萝卜", "chair": "椅子",
    "couch": "沙发", "bed": "床", "dining table": "餐桌", "toilet": "马桶",
    "tv": "电视", "laptop": "笔记本", "mouse": "鼠标", "remote": "遥控器",
    "keyboard": "键盘", "cell phone": "手机", "microwave": "微波炉",
    "oven": "烤箱", "toaster": "烤面包机", "sink": "水槽",
    "refrigerator": "冰箱", "book": "书", "clock": "时钟",
    "vase": "花瓶", "scissors": "剪刀", "teddy bear": "玩具熊",
    "hair drier": "吹风机", "toothbrush": "牙刷",
}


@dataclass
class ObjectResult:
    bbox: tuple[int, int, int, int]
    label: str
    label_cn: str
    confidence: float
    class_id: int


class YoloObjectDetector:
    """YOLO 通用物体检测（COCO 80 类）"""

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

        model_name = self.cfg.objects.model
        model_path = self.cfg.yolo_dir / model_name
        if not model_path.exists():
            raise FileNotFoundError(f"物体检测模型不存在: {model_path}")

        print(f"[Objects] 加载模型: {model_path}")
        self._model = YOLO(str(model_path))

        try:
            import torch
            if self.cfg.objects.device.startswith("cuda") \
                    and torch.cuda.is_available():
                self._device = self.cfg.objects.device
        except ImportError:
            pass
        print(f"[Objects] 使用设备: {self._device}")

    def detect(self, image_bgr: np.ndarray) -> list[ObjectResult]:
        if image_bgr is None or image_bgr.size == 0:
            return []

        results = self._model.predict(
            source=image_bgr,
            conf=self.cfg.objects.conf,
            classes=None,                # ← 检测所有类别
            device=self._device,
            verbose=False,
        )

        out: list[ObjectResult] = []
        for r in results:
            if r.boxes is None:
                continue
            xyxy = r.boxes.xyxy.cpu().numpy()
            confs = r.boxes.conf.cpu().numpy()
            clss = r.boxes.cls.cpu().numpy().astype(int)
            names = r.names  # {id: name}

            for i in range(len(xyxy)):
                x1, y1, x2, y2 = [int(v) for v in xyxy[i]]
                cid = int(clss[i])
                label = names.get(cid, f"cls{cid}")
                out.append(ObjectResult(
                    bbox=(x1, y1, x2, y2),
                    label=label,
                    label_cn=COCO_CN_NAMES.get(label, label),
                    confidence=float(confs[i]),
                    class_id=cid,
                ))

        # 按面积排序
        out.sort(key=lambda o: (o.bbox[2] - o.bbox[0]) * (o.bbox[3] - o.bbox[1]),
                 reverse=True)
        return out[:self.cfg.objects.max_objects]

    def draw(self, image_bgr: np.ndarray,
             objects: list[ObjectResult]) -> np.ndarray:
        """在图上绘制检测框 + 中文标签"""
        vis = image_bgr.copy()
        for o in objects:
            x1, y1, x2, y2 = o.bbox
            # 按类别分配颜色
            color = self._color_for_class(o.class_id)
            cv2.rectangle(vis, (x1, y1), (x2, y2), color, 2)

            tag = f"{o.label_cn} {o.confidence:.2f}"
            # 用 OpenCV 画英文（中文标签在 Controller 侧用 PIL 画，这里简化）
            cv2.putText(vis, tag, (x1 + 4, max(16, y1 - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        (255, 255, 255), 1, cv2.LINE_AA)
        return vis

    @staticmethod
    def _color_for_class(class_id: int) -> tuple[int, int, int]:
        # 简单的稳定颜色分配
        palette = [
            (255, 128, 0), (0, 200, 0), (0, 128, 255),
            (255, 0, 128), (128, 0, 255), (255, 200, 0),
            (0, 200, 200), (200, 100, 100), (100, 200, 100),
            (150, 150, 250),
        ]
        return palette[class_id % len(palette)]