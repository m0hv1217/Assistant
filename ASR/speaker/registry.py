#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SpeakerRegistry —— 声纹库（对称 CV 的 face + storage）

存储：
    data/speaker/
    ├── speakers.db           SQLite：name, gender, age, num_samples, created_at
    └── embeddings/
        └── {hash}.npy        每人一个 (N, 192) ndarray

设计：
    - 文件名用 name 的 SHA1 前 16 位（避免中文/特殊字符问题）
    - append 追加样本（同名累加，不覆盖）
    - 每次变更后自动 reload 匹配矩阵

用法：
    from speaker.registry import SpeakerRegistry
    from speaker.extractor import SpeakerExtractor

    ext = SpeakerExtractor("models/model_speaker/xxx.onnx")
    reg = SpeakerRegistry("data/speaker")

    # 注册
    emb = ext.extract(audio_int16)
    reg.register("张三", emb, gender="M", age=24)

    # 匹配
    emb = ext.extract(new_audio)
    result = reg.match(emb)
    print(result.name, result.similarity)
"""
from __future__ import annotations

import hashlib
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

from .matcher import SpeakerMatcher, SpeakerMatchResult


# ASR root is read on every reload so tests can monkeypatch it.
_ASR_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class SpeakerRow:
    """数据库记录"""
    id: int
    name: str
    gender: str
    age: int
    created_at: str
    emb_path: str
    num_samples: int


class SpeakerRegistry:

    def __init__(self,
                 data_dir: str | Path,
                 threshold: float = 0.60,
                 confident_threshold: float = 0.75):
        """
        参数：
            data_dir:             数据根目录（会创建 speakers.db + embeddings/）
            threshold:            判定"认识"的最低相似度
            confident_threshold:  判定"确定是谁"的高置信度阈值
        """
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.db_path = self.data_dir / "speakers.db"
        self.emb_dir = self.data_dir / "embeddings"
        self.emb_dir.mkdir(exist_ok=True)

        self.matcher = SpeakerMatcher(
            threshold=threshold,
            confident_threshold=confident_threshold,
        )
        self._lock = threading.Lock()

        self._init_schema()
        self.reload()

    # ========================================================
    # 数据库
    # ========================================================

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path))

    def _init_schema(self):
        with self._conn() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS speakers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    gender TEXT DEFAULT '?',
                    age INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    emb_path TEXT NOT NULL,
                    num_samples INTEGER DEFAULT 1
                )
            """)

    def _path_for(self, name: str) -> Path:
        h = hashlib.sha1(name.encode("utf-8")).hexdigest()[:16]
        return self.emb_dir / f"{h}.npy"

    # ========================================================
    # 注册 / 追加
    # ========================================================

    def register(self, name: str, embedding: np.ndarray,
                 gender: str = "?", age: int = 0) -> tuple[Path, int]:
        """
        注册或追加声纹样本。

        参数：
            name:       姓名
            embedding:  (192,) ndarray
            gender:     "M" / "F" / "?"
            age:        年龄

        返回：
            (embedding 文件路径, 当前样本数)
        """
        name = name.strip()
        if not name:
            raise ValueError("name 不能为空")

        emb = np.asarray(embedding, dtype=np.float32).reshape(1, -1)
        p = self._path_for(name)

        with self._lock:
            # 追加到 .npy
            if p.exists():
                old = np.load(p)
                new = np.vstack([old, emb])
            else:
                new = emb
            np.save(p, new)
            count = len(new)

            # 更新 DB
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with self._conn() as c:
                row = c.execute(
                    "SELECT id FROM speakers WHERE name=?", (name,),
                ).fetchone()
                if row:
                    c.execute("""
                        UPDATE speakers
                        SET gender=?, age=?, emb_path=?, num_samples=?
                        WHERE name=?
                    """, (gender, age, str(p.resolve()), count, name))
                else:
                    c.execute("""
                        INSERT INTO speakers
                        (name, gender, age, created_at, emb_path, num_samples)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (name, gender, age, now, str(p.resolve()), count))

        self.reload()
        return p, count

    # ========================================================
    # 匹配
    # ========================================================

    def match(self, embedding: np.ndarray) -> SpeakerMatchResult:
        return self.matcher.match(embedding)

    # ========================================================
    # 重新加载
    # ========================================================

    def reload(self):
        """从磁盘重新加载所有向量，重建匹配矩阵"""
        rows = self.list_persons()
        meta = {}
        by_name = {}
        missing = 0
        for r in rows:
            meta[r.name] = (r.gender, r.age)
            p = Path(r.emb_path)
            if not p.is_absolute():
                p = _ASR_ROOT / p
            p = p.resolve()
            if p.exists():
                try:
                    by_name[r.name] = np.load(p)
                except Exception as e:
                    print(f"[SpeakerRegistry] 加载 {r.name} 失败: {e}")
            else:
                missing += 1
                print(f"[SpeakerRegistry] 声纹文件缺失: {p}")

        self.matcher.build(by_name, meta)
        suffix = f"（缺失 {missing} 个）" if missing else ""
        print(f"[SpeakerRegistry] 已加载 {len(by_name)} 人，"
              f"{self.matcher.num_vectors} 个声纹向量{suffix}")

    # ========================================================
    # 管理
    # ========================================================

    def list_persons(self) -> list[SpeakerRow]:
        with self._conn() as c:
            rows = c.execute("""
                SELECT id, name, gender, age, created_at, emb_path, num_samples
                FROM speakers ORDER BY id
            """).fetchall()
        return [SpeakerRow(*r) for r in rows]

    def get(self, name: str) -> Optional[SpeakerRow]:
        with self._conn() as c:
            r = c.execute("""
                SELECT id, name, gender, age, created_at, emb_path, num_samples
                FROM speakers WHERE name=?
            """, (name,)).fetchone()
        return SpeakerRow(*r) if r else None

    def delete(self, name: str) -> bool:
        """删除一个人（DB + .npy）"""
        with self._lock:
            with self._conn() as c:
                cur = c.execute("DELETE FROM speakers WHERE name=?", (name,))
                deleted_db = cur.rowcount > 0

            p = self._path_for(name)
            deleted_file = False
            if p.exists():
                p.unlink()
                deleted_file = True

        if deleted_db or deleted_file:
            self.reload()
            return True
        return False

    def count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM speakers").fetchone()[0]

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        return {
            "data_dir": str(self.data_dir),
            "num_persons": self.matcher.num_persons,
            "num_vectors": self.matcher.num_vectors,
            "threshold": self.matcher.threshold,
            "confident_threshold": self.matcher.confident_threshold,
            "persons": [
                {
                    "name": r.name,
                    "gender": r.gender,
                    "age": r.age,
                    "num_samples": r.num_samples,
                    "created_at": r.created_at,
                }
                for r in self.list_persons()
            ],
        }