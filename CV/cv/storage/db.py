"""SQLite 存储：persons 表"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass
class PersonRow:
    id: int
    name: str
    gender: str
    age: int
    created_at: str
    emb_path: str
    num_samples: int


class FaceDB:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path))

    def _init_schema(self):
        with self._conn() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS persons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    gender TEXT DEFAULT '?',
                    age INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    emb_path TEXT NOT NULL,
                    num_samples INTEGER DEFAULT 1
                )
            """)

    def upsert(self, name: str, gender: str, age: int,
               emb_path: str, num_samples: int = 1):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as c:
            row = c.execute("SELECT id FROM persons WHERE name=?", (name,)).fetchone()
            if row:
                c.execute("""
                    UPDATE persons SET gender=?, age=?, emb_path=?, num_samples=?
                    WHERE name=?
                """, (gender, age, emb_path, num_samples, name))
            else:
                c.execute("""
                    INSERT INTO persons (name, gender, age, created_at, emb_path, num_samples)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (name, gender, age, now, emb_path, num_samples))

    def get(self, name: str) -> PersonRow | None:
        with self._conn() as c:
            r = c.execute("""
                SELECT id, name, gender, age, created_at, emb_path, num_samples
                FROM persons WHERE name=?
            """, (name,)).fetchone()
        return PersonRow(*r) if r else None

    def list_all(self) -> list[PersonRow]:
        with self._conn() as c:
            rows = c.execute("""
                SELECT id, name, gender, age, created_at, emb_path, num_samples
                FROM persons ORDER BY id
            """).fetchall()
        return [PersonRow(*r) for r in rows]

    def delete(self, name: str) -> bool:
        with self._conn() as c:
            cur = c.execute("DELETE FROM persons WHERE name=?", (name,))
            return cur.rowcount > 0

    def count(self) -> int:
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM persons").fetchone()[0]