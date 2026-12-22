#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
CachedAffectExtractor —— 单线程缓存式 affect 提取

设计：
    - 不使用后台线程（py-feat 的 Detector 不是线程安全的）
    - 在主循环里调用 extract()，内部用"时间阈值"控制真实推理频率
    - 未到阈值时，直接返回上一次的结果（缓存命中）
    - 到阈值时，跑一次真实推理，更新缓存

与 AsyncAffectWorker 的效果相同，但没有跨线程问题。
"""

from __future__ import annotations

import time
from typing import Optional

import numpy as np

from cv.affect.extractor import AffectExtractor
from cv.affect.vector import VisualStateVector, empty_vector


class CachedAffectExtractor:
    """带时间缓存的 affect 提取器（单线程）"""

    def __init__(self, extractor: AffectExtractor,
                 interval_sec: float = 1.5,
                 enabled: bool = True):
        """
        参数：
            extractor:    已初始化的 AffectExtractor
            interval_sec: 两次真实推理之间的最小间隔
            enabled:      是否启用
        """
        self.extractor = extractor
        self.interval = max(0.1, interval_sec)
        self.enabled = enabled

        # 缓存
        self._cached_vector: VisualStateVector = empty_vector()
        self._last_infer_time: float = 0.0

        # 统计
        self.total_calls = 0
        self.total_infers = 0
        self.total_cache_hits = 0
        self.total_ms = 0.0

    # ========================================================
    # 主接口
    # ========================================================

    def extract(self, frame: np.ndarray,
                bbox: Optional[tuple] = None,
                person_name: Optional[str] = None,
                frame_id: int = 0) -> VisualStateVector:
        """
        单线程调用。内部按 interval 决定是否真实推理。

        返回值语义：
            - 若发生真实推理 → 返回本次结果
            - 若命中缓存     → 返回上次结果（.frame_id 是上次的，可用 .timestamp 判断新鲜度）
        """
        self.total_calls += 1

        if not self.enabled:
            return empty_vector(frame_id=frame_id)

        # 判断是否该真实推理
        now = time.time()
        if now - self._last_infer_time >= self.interval:
            # ---- 真实推理 ----
            t0 = time.time()
            v = self.extractor.extract(
                frame, bbox=bbox,
                person_name=person_name,
                frame_id=frame_id,
            )
            elapsed_ms = (time.time() - t0) * 1000
            self.total_ms += elapsed_ms
            self.total_infers += 1
            self._last_infer_time = time.time()
            self._cached_vector = v
            return v
        else:
            # ---- 缓存命中 ----
            self.total_cache_hits += 1
            return self._cached_vector

    # ========================================================
    # 状态查询
    # ========================================================

    def latest(self) -> VisualStateVector:
        """取最新缓存（不触发推理）"""
        return self._cached_vector

    @property
    def cache_age(self) -> float:
        """缓存距离现在多少秒"""
        if self._last_infer_time == 0.0:
            return -1.0
        return time.time() - self._last_infer_time

    def is_fresh(self, threshold_sec: float = 5.0) -> bool:
        """缓存是否足够新鲜"""
        return self.cache_age >= 0 and self.cache_age <= threshold_sec

    def force_refresh(self, frame: np.ndarray,
                      bbox: Optional[tuple] = None,
                      person_name: Optional[str] = None,
                      frame_id: int = 0) -> VisualStateVector:
        """强制立刻推理（忽略 interval）"""
        t0 = time.time()
        v = self.extractor.extract(
            frame, bbox=bbox,
            person_name=person_name,
            frame_id=frame_id,
        )
        elapsed_ms = (time.time() - t0) * 1000
        self.total_ms += elapsed_ms
        self.total_infers += 1
        self._last_infer_time = time.time()
        self._cached_vector = v
        return v

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_infers) if self.total_infers > 0 else 0.0
        hit_rate = (self.total_cache_hits / self.total_calls * 100) if self.total_calls > 0 else 0.0
        return {
            "enabled": self.enabled,
            "interval_sec": self.interval,
            "total_calls": self.total_calls,
            "total_infers": self.total_infers,
            "total_cache_hits": self.total_cache_hits,
            "cache_hit_rate": round(hit_rate, 1),
            "avg_infer_ms": round(avg_ms, 1),
            "cache_age": round(self.cache_age, 2),
        }

    def reset_stats(self):
        self.total_calls = 0
        self.total_infers = 0
        self.total_cache_hits = 0
        self.total_ms = 0.0