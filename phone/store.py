# -*- coding: utf-8 -*-
"""识别结果的落盘、环形缓存、去重与游标。"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

RING_SIZE = 200
SEEN_SIZE = 200


def item_key(item: dict[str, Any]) -> tuple[int, int]:
    """去重主键：(seq, time)。

    手机重启后 seq 会从 1 重来，所以必须把 time 一起带上；
    fileName 只作展示，不能当主键（可能为空/重名）。
    """
    try:
        seq = int(item.get("seq") or 0)
    except Exception:
        seq = 0
    try:
        ts = int(item.get("time") or 0)
    except Exception:
        ts = 0
    return seq, ts


class PhoneStore:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.events_path = self.data_dir / "events.jsonl"
        self.state_path = self.data_dir / "state.json"
        self._lock = threading.RLock()
        self._ring: deque[dict[str, Any]] = deque(maxlen=RING_SIZE)
        self._ring_keys: set[tuple[int, int]] = set()
        self._seen: deque[tuple[int, int]] = deque(maxlen=SEEN_SIZE)
        self._seen_set: set[tuple[int, int]] = set()
        self._cursor = 0
        self._latest_ai: dict[str, Any] = {}
        self.load()

    # ------------------------------------------------------------------
    # 读盘
    # ------------------------------------------------------------------
    def load(self) -> None:
        with self._lock:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._ring.clear()
            self._ring_keys.clear()
            self._seen.clear()
            self._seen_set.clear()
            self._cursor = 0
            self._latest_ai = {}
            if self.events_path.is_file():
                try:
                    with open(self.events_path, "rb") as fh:
                        for raw in fh:
                            raw = raw.strip()
                            if not raw:
                                continue
                            try:
                                item = json.loads(raw.decode("utf-8"))
                            except Exception:
                                continue
                            if not isinstance(item, dict):
                                continue
                            self._ring.append(item)
                            self._ring_keys.add(item_key(item))
                except OSError as exc:
                    print(f"[手机网关] 读取 {self.events_path} 失败：{exc}")
            if self.state_path.is_file():
                try:
                    state = json.loads(self.state_path.read_bytes().decode("utf-8-sig"))
                except Exception:
                    state = {}
                if isinstance(state, dict):
                    try:
                        self._cursor = max(0, int(state.get("cursor") or 0))
                    except Exception:
                        self._cursor = 0
                    seen = state.get("seen")
                    if isinstance(seen, list):
                        for pair in seen[-SEEN_SIZE:]:
                            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                                continue
                            try:
                                key = (int(pair[0]), int(pair[1]))
                            except Exception:
                                continue
                            if key not in self._seen_set:
                                self._seen.append(key)
                                self._seen_set.add(key)
                    ai = state.get("latest_ai")
                    if isinstance(ai, dict):
                        self._latest_ai = ai
                # 兜底：state 里的 seen 被清掉时，用 events 环形缓存继续防重
                for key in self._ring_keys:
                    if key not in self._seen_set:
                        self._seen.append(key)
                        self._seen_set.add(key)

    # ------------------------------------------------------------------
    # 去重与追加
    # ------------------------------------------------------------------
    def is_duplicate(self, item: dict[str, Any]) -> bool:
        key = item_key(item)
        with self._lock:
            return key in self._seen_set or key in self._ring_keys

    def add(self, item: dict[str, Any]) -> bool:
        """追加一条；重复返回 True（不落盘）。"""
        key = item_key(item)
        with self._lock:
            if key in self._seen_set or key in self._ring_keys:
                return True
            line = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            try:
                with open(self.events_path, "ab") as fh:
                    fh.write(line.encode("utf-8") + b"\n")
            except OSError as exc:
                print(f"[手机网关] 写入 {self.events_path} 失败：{exc}")
                raise
            self._ring.append(item)
            self._ring_keys.add(key)
            self._seen.append(key)
            self._seen_set.add(key)
            self._persist_state_locked()
            return False

    # ------------------------------------------------------------------
    # 游标 / 当前结论
    # ------------------------------------------------------------------
    def get_cursor(self) -> int:
        with self._lock:
            return int(self._cursor)

    def set_cursor(self, value: int) -> None:
        with self._lock:
            self._cursor = max(0, int(value))
            self._persist_state_locked()

    def get_latest_ai(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._latest_ai)

    def set_latest_ai(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        with self._lock:
            self._latest_ai = dict(data)
            self._persist_state_locked()

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            n = max(1, min(200, int(limit)))
        except Exception:
            n = 20
        with self._lock:
            return [dict(x) for x in list(self._ring)[-n:]]

    def size(self) -> int:
        with self._lock:
            return len(self._ring)

    def _persist_state_locked(self) -> None:
        state = {
            "cursor": int(self._cursor),
            "seen": [[int(a), int(b)] for a, b in list(self._seen)],
            "latest_ai": self._latest_ai,
            "updated_at": int(time.time() * 1000),
            "events": len(self._ring),
        }
        text = json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        try:
            tmp.write_bytes(text.encode("utf-8"))
            os.replace(tmp, self.state_path)
        except OSError as exc:
            print(f"[手机网关] 写入 {self.state_path} 失败：{exc}")
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
