"""FaceMatcher 单元测试

运行：
    cd CV
    pytest tests/test_face_match.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cv.face.matcher import FaceMatcher


def _norm(v):
    v = v.astype(np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def make_vector(seed, dim=512):
    rng = np.random.default_rng(seed)
    return _norm(rng.standard_normal(dim))


def test_empty_matcher():
    m = FaceMatcher(threshold=0.55)
    m.build({}, {})
    r = m.match(make_vector(1))
    assert r.is_known is False
    assert r.name is None
    assert r.similarity == 0.0
    assert m.num_vectors == 0


def test_exact_match():
    v = make_vector(42)
    m = FaceMatcher(threshold=0.55)
    m.build({"alice": v.reshape(1, -1)}, {"alice": ("F", 25)})
    r = m.match(v)
    assert r.is_known is True
    assert r.name == "alice"
    assert r.similarity > 0.99
    assert r.gender == "F"
    assert r.age == 25


def test_below_threshold():
    va = make_vector(1)
    vb = make_vector(2)   # 正交随机，相似度接近 0
    m = FaceMatcher(threshold=0.55)
    m.build({"alice": va.reshape(1, -1)}, {"alice": ("F", 25)})
    r = m.match(vb)
    assert r.is_known is False
    assert r.similarity < 0.55


def test_multiple_samples_same_person():
    """同一人多角度样本，取最高相似度"""
    v1 = make_vector(10)
    v2 = make_vector(11)
    # 构造一个和 v1 高度相似的查询
    query = _norm(v1 * 0.9 + v2 * 0.1)
    m = FaceMatcher(threshold=0.55)
    m.build({"bob": np.vstack([v1, v2])}, {"bob": ("M", 30)})
    r = m.match(query)
    assert r.is_known is True
    assert r.name == "bob"
    assert r.similarity > 0.8
    assert m.num_vectors == 2


def test_multi_person_picks_best():
    """多人库，应该选中相似度最高的那个"""
    va = make_vector(100)
    vb = make_vector(200)
    query = _norm(va * 0.95 + vb * 0.05)   # 更接近 va
    m = FaceMatcher(threshold=0.5)
    m.build(
        {"alice": va.reshape(1, -1), "bob": vb.reshape(1, -1)},
        {"alice": ("F", 25), "bob": ("M", 28)},
    )
    r = m.match(query)
    assert r.name == "alice"
    assert r.is_known is True


def test_known_names():
    va = make_vector(1)
    vb = make_vector(2)
    m = FaceMatcher(threshold=0.55)
    m.build(
        {"alice": va.reshape(1, -1), "bob": vb.reshape(1, -1)},
        {"alice": ("F", 25), "bob": ("M", 28)},
    )
    assert sorted(m.known_names) == ["alice", "bob"]


def test_unnormalized_input():
    """未归一化的向量也能正确匹配"""
    raw = np.random.default_rng(7).standard_normal(512).astype(np.float32) * 100
    m = FaceMatcher(threshold=0.55)
    m.build({"x": raw.reshape(1, -1)}, {"x": ("M", 20)})
    r = m.match(raw)
    assert r.is_known is True
    assert r.name == "x"
    assert r.similarity > 0.99