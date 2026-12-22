"""向量文件管理：每人一个 .npy，形状 (N, 512)"""
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np


class VectorStore:
    def __init__(self, emb_dir: Path):
        self.emb_dir = Path(emb_dir)
        self.emb_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str) -> Path:
        # 用 hash 做文件名，避免中文/特殊字符问题
        h = hashlib.sha1(name.encode("utf-8")).hexdigest()[:16]
        return self.emb_dir / f"{h}.npy"

    def append(self, name: str, embedding: np.ndarray) -> tuple[Path, int]:
        """追加一个向量，返回 (文件路径, 当前样本数)"""
        p = self._path(name)
        emb = embedding.astype(np.float32).reshape(1, -1)
        if p.exists():
            old = np.load(p)
            new = np.vstack([old, emb])
        else:
            new = emb
        np.save(p, new)
        return p, len(new)

    def load(self, name: str) -> np.ndarray | None:
        p = self._path(name)
        return np.load(p) if p.exists() else None

    def load_all(self) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        for p in self.emb_dir.glob("*.npy"):
            try:
                out[p.stem] = np.load(p)
            except Exception:
                pass
        return out

    def delete(self, name: str) -> bool:
        p = self._path(name)
        if p.exists():
            p.unlink()
            return True
        return False

    def path_for(self, name: str) -> Path:
        return self._path(name)