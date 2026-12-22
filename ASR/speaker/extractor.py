#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SpeakerExtractor —— CAM++ 声纹提取器封装

模型：3D-Speaker CAM++（中英双语，192 维 embedding）
输入：16kHz int16 音频
输出：192 维归一化 embedding（np.ndarray）

设计：
    - 惰性加载：第一次 extract() 时才加载模型
    - 线程安全：内部用锁保护（虽然调用频率低）
    - 优雅降级：加载失败 / 推理异常 → 返回 None
    - 短音频过滤：< 0.5 秒的音频直接跳过（声纹不稳）

用法：
    from speaker.extractor import SpeakerExtractor

    ext = SpeakerExtractor(model_path="models/model_speaker/xxx.onnx")
    emb = ext.extract(audio_int16)   # → np.ndarray(192,) 或 None
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np


class SpeakerExtractor:
    """CAM++ 声纹提取器"""

    # 最小音频时长（秒）——太短提取不稳
    MIN_AUDIO_SEC = 0.5

    # 最大音频时长（秒）——太长浪费算力，截取尾部
    MAX_AUDIO_SEC = 10.0

    def __init__(self,
                 model_path: str | Path,
                 sample_rate: int = 16000,
                 num_threads: int = 2,
                 provider: str = "cpu",
                 enabled: bool = True):
        """
        参数：
            model_path:  CAM++ ONNX 模型路径
            sample_rate: 采样率（固定 16000）
            num_threads: ONNX Runtime 线程数
            provider:    "cpu" | "cuda"
            enabled:     总开关
        """
        self.model_path = Path(model_path)
        self.sr = sample_rate
        self.num_threads = num_threads
        self.provider = provider
        self.enabled = enabled

        self._extractor = None
        self._init_failed = False
        self._lock = threading.Lock()

        # 统计
        self.total_extracts = 0
        self.total_failures = 0
        self.total_skipped_short = 0
        self.total_ms = 0.0

    # ========================================================
    # 初始化（惰性）
    # ========================================================

    def _init_extractor(self):
        if self._extractor is not None or self._init_failed:
            return

        try:
            import sherpa_onnx
        except ImportError:
            print("[Speaker] sherpa_onnx 未安装")
            self._init_failed = True
            return

        if not self.model_path.exists():
            print(f"[Speaker] 模型不存在: {self.model_path}")
            self._init_failed = True
            return

        print(f"[Speaker] 加载声纹模型: {self.model_path.name}")
        try:
            t0 = time.time()
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(self.model_path),
                num_threads=self.num_threads,
                provider=self.provider,
                debug=False,
            )
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            print(f"[Speaker] 加载成功，耗时 {time.time() - t0:.1f}s  "
                  f"(dim={self._extractor.dim})")
        except Exception as e:
            print(f"[Speaker] 加载失败: {type(e).__name__}: {e}")
            self._init_failed = True

    # ========================================================
    # 主接口
    # ========================================================

    def extract(self, audio_int16: np.ndarray) -> Optional[np.ndarray]:
        """
        从一段音频提取声纹 embedding。

        参数：
            audio_int16: int16 音频数组

        返回：
            np.ndarray，形状 (192,)，已 L2 归一化
            失败 / 太短 / 未启用 → None
        """
        if not self.enabled or self._init_failed:
            return None

        self._init_extractor()
        if self._extractor is None:
            return None

        if audio_int16 is None or len(audio_int16) == 0:
            return None

        # 长度检查
        n_samples = len(audio_int16)
        min_samples = int(self.MIN_AUDIO_SEC * self.sr)
        max_samples = int(self.MAX_AUDIO_SEC * self.sr)

        if n_samples < min_samples:
            self.total_skipped_short += 1
            return None

        # 太长则截取尾部（最新信息更有代表性）
        if n_samples > max_samples:
            audio_int16 = audio_int16[-max_samples:]

        # 推理
        with self._lock:
            try:
                t0 = time.time()
                samples = audio_int16.astype(np.float32) / 32768.0

                stream = self._extractor.create_stream()
                stream.accept_waveform(self.sr, samples)
                stream.input_finished()

                emb_list = self._extractor.compute(stream)
                if emb_list is None or len(emb_list) == 0:
                    self.total_failures += 1
                    return None

                emb = np.asarray(emb_list, dtype=np.float32)

                # L2 归一化
                norm = np.linalg.norm(emb)
                if norm > 0:
                    emb = emb / norm

                elapsed_ms = (time.time() - t0) * 1000
                self.total_ms += elapsed_ms
                self.total_extracts += 1

                return emb

            except Exception as e:
                self.total_failures += 1
                print(f"[Speaker] 提取失败: {type(e).__name__}: {e}")
                return None

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_extracts
                  if self.total_extracts > 0 else 0.0)
        return {
            "enabled": self.enabled,
            "loaded": self._extractor is not None,
            "init_failed": self._init_failed,
            "model_path": str(self.model_path),
            "sample_rate": self.sr,
            "embedding_dim": (self._extractor.dim
                              if self._extractor is not None else 0),
            "total_extracts": self.total_extracts,
            "total_failures": self.total_failures,
            "total_skipped_short": self.total_skipped_short,
            "avg_ms": round(avg_ms, 1),
        }

    def reset_stats(self):
        self.total_extracts = 0
        self.total_failures = 0
        self.total_skipped_short = 0
        self.total_ms = 0.0

    @property
    def is_loaded(self) -> bool:
        return self._extractor is not None

    @property
    def embedding_dim(self) -> int:
        if self._extractor is None:
            return 0
        return self._extractor.dim