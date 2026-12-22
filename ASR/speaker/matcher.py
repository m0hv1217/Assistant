#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SpeakerMatcher —— 声纹匹配（Top-K mean）

对称 CV 的 cv/face/matcher.py

匹配策略：
    1. 把所有注册样本拼成一个 (N, 192) 矩阵
    2. 查询 embedding (192,) 与矩阵做点积（已归一化则等价于余弦）
    3. 按人名分组，对每个人取 Top-K 相似度的均值作为该人的得分
    4. 取分最高的人名，与阈值比较

为什么用 Top-K mean 而不是 max：
    - max 对单个离群样本敏感（一段环境音可能让某人虚高）
    - Top-K mean 更稳，K=3 时兼顾鲁棒性和区分度

阈值：
    - 0.75+  高置信度"确定是谁"
    - 0.60-0.75  低置信度"可能是谁"
    - < 0.60  陌生人
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


# Top-K 的 K 值（对每个人取前 K 个最相似的样本求均值）
TOPK = 3


@dataclass
class SpeakerMatchResult:
    """匹配结果"""
    name: str | None
    similarity: float
    is_known: bool
    is_confident: bool
    gender: str | None = None
    age: int | None = None


class SpeakerMatcher:

    def __init__(self, threshold: float = 0.60,
                 confident_threshold: float = 0.75,
                 topk: int = TOPK):
        """
        参数：
            threshold:            判定"认识"的最低相似度
            confident_threshold:  判定"确定是谁"的高置信度阈值
            topk:                 每人取前 K 个最相似样本的均值（默认 3）
        """
        self.threshold = threshold
        self.confident_threshold = confident_threshold
        self.topk = max(1, topk)

        self._matrix: np.ndarray | None = None       # (N, 192)
        self._labels: list[str] = []                 # 每个人名对应到样本
        self._meta: dict[str, tuple[str, int]] = {}  # {name: (gender, age)}

        # 人名 → 该人名在矩阵中的行索引列表
        # build() 时构造一次，match() 时复用
        self._name_to_indices: dict[str, list[int]] = {}

    # ========================================================
    # 构建匹配矩阵
    # ========================================================

    def build(self, vectors_by_name: dict[str, np.ndarray],
              meta: dict[str, tuple[str, int]] | None = None):
        """
        vectors_by_name: {name: (N, 192) ndarray}
        meta:            {name: (gender, age)}，可选
        """
        mats, labels = [], []
        for name, arr in vectors_by_name.items():
            if arr is None or arr.size == 0:
                continue
            arr = np.asarray(arr, dtype=np.float32)
            if arr.ndim == 1:
                arr = arr.reshape(1, -1)

            # L2 归一化
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1
            arr = arr / norms

            mats.append(arr)
            labels.extend([name] * arr.shape[0])

        if not mats:
            self._matrix = None
            self._labels = []
            self._meta = meta or {}
            self._name_to_indices = {}
            return

        self._matrix = np.vstack(mats).astype(np.float32)
        self._labels = labels
        self._meta = meta or {}

        # 构造 name → indices 映射
        self._name_to_indices = {}
        for i, name in enumerate(self._labels):
            self._name_to_indices.setdefault(name, []).append(i)

    # ========================================================
    # 匹配
    # ========================================================

    def match(self, embedding: np.ndarray) -> SpeakerMatchResult:
        if self._matrix is None or self._matrix.size == 0:
            return SpeakerMatchResult(
                name=None, similarity=0.0,
                is_known=False, is_confident=False,
            )

        q = np.asarray(embedding, dtype=np.float32).reshape(-1)
        q = q / (np.linalg.norm(q) + 1e-9)

        sims = self._matrix @ q       # (N,)

        # ---- 按人名分组，每人取 Top-K 均值 ----
        best_name: str | None = None
        best_score: float = -1.0

        for name, idxs in self._name_to_indices.items():
            person_sims = sims[idxs]
            k = min(self.topk, len(person_sims))

            # np.partition 是 O(N)，比 sort O(N log N) 快
            if k < len(person_sims):
                top_k_vals = np.partition(person_sims, -k)[-k:]
            else:
                top_k_vals = person_sims

            score = float(top_k_vals.mean())

            if score > best_score:
                best_score = score
                best_name = name

        if best_name is None:
            return SpeakerMatchResult(
                name=None, similarity=0.0,
                is_known=False, is_confident=False,
            )

        # ---- 阈值判定 ----
        if best_score < self.threshold:
            return SpeakerMatchResult(
                name=None, similarity=best_score,
                is_known=False, is_confident=False,
            )

        is_confident = best_score >= self.confident_threshold
        gender, age = self._meta.get(best_name, ("?", 0))

        return SpeakerMatchResult(
            name=best_name,
            similarity=best_score,
            is_known=True,
            is_confident=is_confident,
            gender=gender,
            age=age,
        )

    # ========================================================
    # 属性
    # ========================================================

    @property
    def known_names(self) -> list[str]:
        return sorted(set(self._labels))

    @property
    def num_vectors(self) -> int:
        return 0 if self._matrix is None else self._matrix.shape[0]

    @property
    def num_persons(self) -> int:
        return len(self.known_names)