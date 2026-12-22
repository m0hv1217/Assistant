# -*- coding: utf-8 -*-
"""ASR 文本后处理：热词表 + 同音纠错（2026-10-22）

设计原则（安全第一）：
  * 只在「四条边界」同时满足时替换：
      1. 目标词在热词表里
      2. 候选词与目标词**拼音完全一致**
      3. 字符编辑距离 ≤ 1（只改一个字）
      4. 词长 ≥ 2（单字不纠，避免"你/拟""我/窝"）
  * 热词表改文件即生效（按 mtime 热加载），不用重启服务
  * 只纠"词"，不改整句，最坏情况是某个词没纠对，不会把句子改坏

用法：
    from stream import textfix
    fixed, changes = textfix.correct("打开客厅等")
    # fixed -> "打开客厅灯", changes -> [("客厅等", "客厅灯")]
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Iterable, Optional

ASR_ROOT = Path(__file__).resolve().parent.parent
ASSISTANT_ROOT = ASR_ROOT.parent
DEFAULT_HOTWORDS = ASSISTANT_ROOT / "config" / "hotwords.txt"

# 只纠 2–6 字的词，太长既慢又容易误伤
MIN_LEN, MAX_LEN = 2, 6

_lock = threading.Lock()
_cache: dict = {"path": None, "mtime": -1.0, "words": [], "py": {}}


def _pinyin(text: str) -> str:
    """整串转无声调拼音（忽略非汉字）。"""
    try:
        from pypinyin import Style, lazy_pinyin
    except Exception:
        return ""
    try:
        return "".join(lazy_pinyin(text, style=Style.NORMAL, errors="ignore"))
    except Exception:
        return ""


def _edit_distance_le1(a: str, b: str) -> bool:
    """字符编辑距离是否 ≤ 1（长度相等或差 1）。"""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = sum(1 for x, y in zip(a, b) if x != y)
        return diff <= 1
    # 长度差 1：短串能否通过插入一个字符变成长串
    short, long = (a, b) if la < lb else (b, a)
    i = j = 0
    skipped = False
    while i < len(short) and j < len(long):
        if short[i] == long[j]:
            i += 1
            j += 1
            continue
        if skipped:
            return False
        skipped = True
        j += 1
    return True


def load_hotwords(path: Optional[Path] = None, force: bool = False) -> list[str]:
    """读热词表（每行一个词，# 开头为注释）；按 mtime 热加载。"""
    p = Path(path) if path else DEFAULT_HOTWORDS
    try:
        mtime = os.path.getmtime(p)
    except OSError:
        mtime = -1.0

    with _lock:
        if (not force and _cache["path"] == str(p)
                and _cache["mtime"] == mtime):
            return _cache["words"]

        words: list[str] = []
        if mtime >= 0:
            try:
                for raw in p.read_text(encoding="utf-8").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if MIN_LEN <= len(line) <= MAX_LEN:
                        words.append(line)
            except OSError:
                words = []
        # 去重保序
        seen, uniq = set(), []
        for w in words:
            if w not in seen:
                seen.add(w)
                uniq.append(w)
        py = {w: _pinyin(w) for w in uniq if _pinyin(w)}
        _cache.update(path=str(p), mtime=mtime, words=uniq, py=py)
        return uniq


def correct(text: str, path: Optional[Path] = None) -> tuple[str, list[tuple[str, str]]]:
    """同音纠错；返回 (纠正后文本, [(原文片段, 纠正后片段), ...])。"""
    if not text or len(text) < MIN_LEN:
        return text, []
    words = load_hotwords(path)
    if not words:
        return text, []

    changes: list[tuple[str, str]] = []
    out = text
    for word in words:
        if word in out:
            continue                       # 已经是对的，跳过
        py_target = _cache["py"].get(word) or _pinyin(word)
        if not py_target:
            continue
        n = len(word)
        i = 0
        while i + n <= len(out):
            window = out[i:i + n]
            if window == word or _pinyin(window) != py_target:
                i += 1
                continue
            if not _edit_distance_le1(window, word):
                i += 1
                continue
            out = out[:i] + word + out[i + n:]
            changes.append((window, word))
            i += n                          # 替换后跳过该词，避免重复匹配
    return out, changes


def reload() -> list[str]:
    """强制重载热词表（调试/测试用）。"""
    return load_hotwords(force=True)


def hotwords_path() -> Path:
    return DEFAULT_HOTWORDS


def load_from(path: Path) -> list[str]:
    """加载指定文件（测试用）。"""
    return load_hotwords(path, force=True)


if __name__ == "__main__":
    import sys
    sample = sys.argv[1] if len(sys.argv) > 1 else "打开客厅等"
    fixed, changes = correct(sample)
    print("热词数:", len(load_hotwords()))
    print("原文:", sample)
    print("纠正:", fixed)
    print("改动:", changes)
