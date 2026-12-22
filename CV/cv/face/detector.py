"""InsightFace 封装 —— 检测 + 识别 + 性别年龄 + 活体"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

from cv.config import CVConfig, load_config


# ---- 内部结果数据结构（不与 pydantic 耦合） ----
@dataclass
class FaceResult:
    bbox: tuple[int, int, int, int]
    embedding: np.ndarray      # (512,) 已归一化
    gender: str                # "M" | "F" | "?"
    age: int
    det_score: float
    is_live: bool = True
    liveness_score: Optional[float] = None


class FaceDetector:
    """InsightFace 统一封装。

    用法::
        det = FaceDetector()          # 用默认配置
        faces = det.detect(image_bgr) # image_bgr: np.ndarray HxWx3
    """

    # 各模型「缺一个就跑不起来」的文件名（名字来源：insightface 官方包）
    _MODEL_FILES = {
        "buffalo_l": ("det_10g.onnx", "w600k_r50.onnx"),
        "antelopev2": ("scrfd_10g_bnkps.onnx", "glintr100.onnx"),
    }

    def __init__(self, config: Optional[CVConfig] = None):
        self.cfg = config or load_config()
        self._app = None
        self._providers = None
        self._init_app()

    # ------------------------------------------------------------------
    def _init_app(self):
        # 1. 整理目录布局（自动把 buffalo_l/ 移到 models/buffalo_l/）
        model_dir = self.cfg.ensure_models_layout()

        # 2. 设置 INSIGHTFACE_HOME
        #    insightface 会去 <INSIGHTFACE_HOME>/models/<name>/ 找模型
        os.environ["INSIGHTFACE_HOME"] = str(self.cfg.insightface_root)

        # 3. 检查模型文件是否到位
        # 2026-12-04 修：原来只会检查 buffalo_l 的 det_10g.onnx。换成 antelopev2
        # 后它的检测模型叫 scrfd_10g_bnkps.onnx，于是每次启动都误报「缺 det_10g」
        # → insightface 以为没下载，跑去 GitHub 拉一遍（日志里那 18 秒就是它）。
        need = self._MODEL_FILES.get(
            str(getattr(self.cfg.face, "model", "") or "").lower(),
            ("det_10g.onnx",))
        missing = [f for f in need if not (model_dir / f).exists()]
        if missing:
            print(f"[FaceDetector] [警告] {self.cfg.face.model} 缺文件: "
                  f"{', '.join(missing)}（{model_dir}）")
            print("[FaceDetector] insightface 会尝试从 GitHub 下载，首次启动会慢十几秒")
        else:
            print(f"[FaceDetector] 使用本地模型: {model_dir}"
                  f"（{self.cfg.face.model}，{len(need)} 个必需文件齐全）")

        try:
            from insightface.app import FaceAnalysis
        except ImportError:
            print("[FaceDetector] 未安装 insightface，请先：pip install insightface onnxruntime-gpu")
            raise

        # 4. Provider 选择
        if self.cfg.face.use_gpu:
            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        else:
            providers = ["CPUExecutionProvider"]
        self._providers = providers

        # 5. 构造 FaceAnalysis
        allowed = ["detection", "recognition", "genderage"]
        kwargs = dict(
            name=self.cfg.face.model,
            root=str(self.cfg.insightface_root),   # ← 关键：显式传 root
            providers=providers,
            allowed_modules=allowed,
        )

        if self.cfg.liveness.enable:
            kwargs["addons"] = ["liveness"]
            kwargs["liveness_mode"] = self.cfg.liveness.mode
            kwargs["liveness_threshold"] = self.cfg.liveness.threshold

        try:
            self._app = FaceAnalysis(**kwargs)
        except TypeError:
            print("[FaceDetector] 当前 insightface 不支持活体插件，降级为无活体")
            kwargs.pop("addons", None)
            kwargs.pop("liveness_mode", None)
            kwargs.pop("liveness_threshold", None)
            self._app = FaceAnalysis(**kwargs)

        self._app.prepare(
            ctx_id=0 if self.cfg.face.use_gpu else -1,
            det_size=self.cfg.face.det_size,
        )
        print(f"[FaceDetector] 模型 {self.cfg.face.model} 已加载，providers={providers}")

    # ------------------------------------------------------------------
    def detect(self, image_bgr: np.ndarray) -> list[FaceResult]:
        """对一帧做检测，返回所有人脸结果。"""
        if image_bgr is None or image_bgr.size == 0:
            return []

        faces = self._app.get(image_bgr)
        results: list[FaceResult] = []

        for f in faces:
            emb = getattr(f, "embedding", None)
            if emb is None:
                continue
            emb = emb.astype(np.float32)
            norm = np.linalg.norm(emb)
            if norm > 0:
                emb = emb / norm

            # gender: insightface 用 1=男, 0=女
            g_raw = getattr(f, "gender", None)
            if g_raw is None:
                gender = "?"
            else:
                gender = "M" if int(g_raw) == 1 else "F"

            age = int(getattr(f, "age", 0))

            # 活体（可能在 f["liveness"]，字段名视版本而定）
            is_live, live_score = True, None
            lv = None
            try:
                lv = getattr(f, "liveness", None)
                if lv is None and hasattr(f, "__getitem__"):
                    lv = f["liveness"]
            except Exception:
                lv = None
            if lv is not None:
                is_live = bool(getattr(lv, "is_live", True))
                live_score = float(getattr(lv, "live_score", 0.0))

            results.append(FaceResult(
                bbox=tuple(int(v) for v in f.bbox),
                embedding=emb,
                gender=gender,
                age=age,
                det_score=float(getattr(f, "det_score", 0.0)),
                is_live=is_live,
                liveness_score=live_score,
            ))

        return results

    # ------------------------------------------------------------------
    def detect_from_file(self, path: str | Path) -> list[FaceResult]:
        """从图片文件检测。"""
        import cv2
        img = cv2.imread(str(path))
        if img is None:
            raise FileNotFoundError(f"无法读取图片: {path}")
        return self.detect(img)

    # ------------------------------------------------------------------
    @property
    def providers(self) -> list[str]:
        return self._providers or []