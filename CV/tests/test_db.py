"""FaceDB 单元测试

运行：
    pytest tests/test_db.py -v
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cv.storage.db import FaceDB
from cv.storage.vectors import VectorStore


@pytest.fixture
def tmp_db():
    with tempfile.TemporaryDirectory() as d:
        db_path = Path(d) / "faces.db"
        yield FaceDB(db_path)


def test_empty_db(tmp_db):
    assert tmp_db.count() == 0
    assert tmp_db.list_all() == []
    assert tmp_db.get("nobody") is None


def test_upsert_insert(tmp_db):
    tmp_db.upsert("alice", "F", 25, "/tmp/alice.npy", 1)
    assert tmp_db.count() == 1
    row = tmp_db.get("alice")
    assert row is not None
    assert row.name == "alice"
    assert row.gender == "F"
    assert row.age == 25
    assert row.num_samples == 1


def test_upsert_update(tmp_db):
    tmp_db.upsert("alice", "F", 25, "/tmp/alice.npy", 1)
    tmp_db.upsert("alice", "F", 25, "/tmp/alice.npy", 5)   # 更新样本数
    assert tmp_db.count() == 1   # 不应重复插入
    row = tmp_db.get("alice")
    assert row.num_samples == 5


def test_list_multiple(tmp_db):
    tmp_db.upsert("alice", "F", 25, "/tmp/a.npy", 1)
    tmp_db.upsert("bob", "M", 30, "/tmp/b.npy", 2)
    tmp_db.upsert("carol", "F", 28, "/tmp/c.npy", 3)
    rows = tmp_db.list_all()
    assert len(rows) == 3
    names = [r.name for r in rows]
    assert "alice" in names
    assert "bob" in names
    assert "carol" in names


def test_delete(tmp_db):
    tmp_db.upsert("alice", "F", 25, "/tmp/a.npy", 1)
    assert tmp_db.delete("alice") is True
    assert tmp_db.count() == 0
    assert tmp_db.get("alice") is None


def test_delete_not_exist(tmp_db):
    assert tmp_db.delete("nobody") is False


# ============================================================
# VectorStore
# ============================================================

@pytest.fixture
def tmp_store():
    with tempfile.TemporaryDirectory() as d:
        yield VectorStore(Path(d))


def test_store_append_new(tmp_store):
    import numpy as np
    v = np.random.randn(512).astype(np.float32)
    path, count = tmp_store.append("alice", v)
    assert count == 1
    assert path.exists()


def test_store_append_stacks(tmp_store):
    import numpy as np
    v1 = np.random.randn(512).astype(np.float32)
    v2 = np.random.randn(512).astype(np.float32)
    _, c1 = tmp_store.append("alice", v1)
    _, c2 = tmp_store.append("alice", v2)
    assert c1 == 1
    assert c2 == 2

    loaded = tmp_store.load("alice")
    assert loaded is not None
    assert loaded.shape == (2, 512)


def test_store_load_missing(tmp_store):
    assert tmp_store.load("nobody") is None


def test_store_delete(tmp_store):
    import numpy as np
    v = np.random.randn(512).astype(np.float32)
    tmp_store.append("alice", v)
    assert tmp_store.delete("alice") is True
    assert tmp_store.load("alice") is None
    assert tmp_store.delete("alice") is False


def test_store_hash_stable(tmp_store):
    """同一个名字应该总是映射到同一个文件"""
    p1 = tmp_store.path_for("alice")
    p2 = tmp_store.path_for("alice")
    assert p1 == p2
    # 不同名字不同文件
    p3 = tmp_store.path_for("bob")
    assert p1 != p3