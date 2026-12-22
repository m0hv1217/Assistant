"""向量匹配：余弦相似度 + 阈值"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class MatchResult:
    name: str | None
    similarity: float
    is_known: bool
    gender: str | None = None
    age: int | None = None


class FaceMatcher:
    def __init__(self, threshold: float = 0.55):
        self.threshold = threshold
        self._matrix: np.ndarray | None = None
        self._labels: list[str] = []
        self._meta: dict[str, tuple[str, int]] = {}

    def build(self, vectors_by_name: dict[str, np.ndarray],
              meta: dict[str, tuple[str, int]]):
        """vectors_by_name: {name: (N, 512)}; meta: {name: (gender, age)}"""
        mats, labels = [], []
        for name, arr in vectors_by_name.items():
            if arr is None or arr.size == 0:
                continue
            arr = arr.reshape(-1, arr.shape[-1]) if arr.ndim > 1 else arr.reshape(1, -1)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1
            arr = arr / norms
            mats.append(arr.astype(np.float32))
            labels.extend([name] * arr.shape[0])

        if not mats:
            self._matrix = None
            self._labels = []
            self._meta = meta
            return

        self._matrix = np.vstack(mats)
        self._labels = labels
        self._meta = meta

    def match(self, embedding: np.ndarray) -> MatchResult:
        if self._matrix is None or self._matrix.size == 0:
            return MatchResult(name=None, similarity=0.0, is_known=False)

        q = embedding.astype(np.float32).reshape(-1)
        q = q / (np.linalg.norm(q) + 1e-9)
        sims = self._matrix @ q
        idx = int(np.argmax(sims))
        best_sim = float(sims[idx])
        name = self._labels[idx]

        if best_sim >= self.threshold:
            g, a = self._meta.get(name, ("?", 0))
            return MatchResult(name=name, similarity=best_sim,
                               is_known=True, gender=g, age=a)
        return MatchResult(name=None, similarity=best_sim, is_known=False)

    @property
    def known_names(self) -> list[str]:
        return sorted(set(self._labels))

    @property
    def num_vectors(self) -> int:
        return 0 if self._matrix is None else self._matrix.shape[0]