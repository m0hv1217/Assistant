# -*- coding: utf-8 -*-
"""推送与拉取共用的入库逻辑：字段兜底、名字映射、去重。"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .store import PhoneStore


@dataclass
class IngestResult:
    item: dict[str, Any]
    duplicate: bool
    accepted: bool


def _to_int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except Exception:
        return None


def normalize_item(raw: dict[str, Any], default_time_ms: int | None = None) -> dict[str, Any]:
    """把手机给的一条记录整理成固定形状。

    只使用结构化字段；aiLabel 原样保留但**不解析**（它没有可靠分隔符）。
    """
    raw = raw if isinstance(raw, dict) else {}
    now_ms = int(default_time_ms if default_time_ms is not None else time.time() * 1000)
    kind = str(raw.get("kind") or "video").strip().lower()
    if kind not in ("video", "audio"):
        kind = "video"
    try:
        seq = int(raw.get("seq") or 0)
    except Exception:
        seq = 0
    try:
        ts = int(raw.get("time") or now_ms)
    except Exception:
        ts = now_ms
    item: dict[str, Any] = {
        "seq": seq,
        "time": ts,
        "kind": kind,
        "fileName": str(raw.get("fileName") or ""),
        "durationMs": _to_int_or_none(raw.get("durationMs")) or 0,
        "personCount": _to_int_or_none(raw.get("personCount")),
        "faceCount": _to_int_or_none(raw.get("faceCount")),
        "faceName": None,
        "speakerName": None,
    }
    label = raw.get("aiLabel")
    if isinstance(label, str) and label.strip():
        item["aiLabel"] = label.strip()
    for key in ("faceName", "speakerName"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            item[key] = value.strip()
    return item


def extract_payload(payload: Any) -> list[dict[str, Any]]:
    """接受单对象 / {"items":[...]} / [...] 三种 body。"""
    if isinstance(payload, dict):
        if isinstance(payload.get("items"), list):
            return [x for x in payload["items"] if isinstance(x, dict)]
        # {"latest":..,"count":..,"items":..} 之外的单条结论，也允许
        return [payload]
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


def load_name_map(db_path: str | Path) -> dict[str, str]:
    """从档案库读「手机可能报的名字 → 档案显示名」。

    - display_name 与 aliases_json 都算命中；
    - 手机哨兵「陌生人」不在这里处理（ingest 里精确映射）；
    - 只有一个人的时候，额外把手机旧口径「本人」映射到这个人。
    """
    path = Path(db_path)
    mapping: dict[str, str] = {}
    if not path.is_file():
        return mapping
    try:
        uri_path = path.resolve().as_posix()
        con = sqlite3.connect(f"file:{uri_path}?mode=ro&immutable=1", uri=True)
        try:
            rows = con.execute(
                "SELECT display_name, aliases_json FROM people WHERE enabled=1 ORDER BY id"
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:
        print(f"[手机网关] 读档案库人名失败（{path}）：{type(exc).__name__}: {exc}")
        return mapping

    display_names: list[str] = []
    for display, aliases_json in rows:
        display = str(display or "").strip()
        if not display:
            continue
        display_names.append(display)
        mapping[display] = display
        mapping[display.casefold()] = display
        try:
            aliases = json.loads(aliases_json or "[]")
        except Exception:
            aliases = []
        if isinstance(aliases, list):
            for alias in aliases:
                alias = str(alias or "").strip()
                if alias:
                    mapping[alias] = display
                    mapping[alias.casefold()] = display
    if len(display_names) == 1:
        mapping["本人"] = display_names[0]
    return mapping


class PhoneIngestor:
    def __init__(self, store: PhoneStore, name_map: dict[str, str] | None = None):
        self.store = store
        self.name_map = dict(name_map or {})

    def set_name_map(self, name_map: dict[str, str]) -> None:
        self.name_map = dict(name_map or {})

    def map_name(self, name: str | None) -> str | None:
        if name is None:
            return None
        s = str(name).strip()
        if not s:
            return None
        if s == "陌生人":          # 精确相等，不用 in
            return "不认识的人"
        return self.name_map.get(s) or self.name_map.get(s.casefold()) or s

    def ingest_item(self, raw: dict[str, Any], source: str = "unknown") -> IngestResult:
        item = normalize_item(raw)
        item["faceName"] = self.map_name(item.get("faceName"))
        item["speakerName"] = self.map_name(item.get("speakerName"))
        duplicate = self.store.add(item)
        return IngestResult(item=item, duplicate=duplicate, accepted=not duplicate)

    def ingest_payload(self, payload: Any, source: str = "unknown") -> list[IngestResult]:
        results: list[IngestResult] = []
        for raw in extract_payload(payload):
            results.append(self.ingest_item(raw, source=source))
        return results
