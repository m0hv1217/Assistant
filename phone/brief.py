# -*- coding: utf-8 -*-
"""把最近的结构化识别结论压成一句中文背景。

铁律：
- 只读 kind/time/faceName/speakerName/personCount/faceCount；
- **不解析 aiLabel**（可选、是给人看的原文，没有可靠分隔符）；
- 手机不提供 similarity 字段，所以文案里不出现「相似度」。
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Callable

MERGE_GAP_MS = 10 * 60 * 1000


def _map_name(name: Any, resolver: Callable[[str], str] | None = None) -> str:
    if name is None:
        return ""
    s = str(name).strip()
    if not s:
        return ""
    if s == "陌生人":          # 精确相等
        return "不认识的人"
    if resolver is not None:
        try:
            return resolver(s) or s
        except Exception:
            return s
    return s


def _conclusion(event: dict[str, Any],
                resolver: Callable[[str], str] | None = None) -> tuple[str, str]:
    """返回 (kind, 结论)。没有可用结论时结论为空串。"""
    kind = str(event.get("kind") or "video").lower()
    face = _map_name(event.get("faceName"), resolver)
    speaker = _map_name(event.get("speakerName"), resolver)

    if kind == "audio":
        if not speaker:
            return kind, ""
        if speaker == "不认识的人":
            return kind, "有声音但没听出是谁"
        return kind, f"有声音，认出了{speaker}"

    if face:
        if face == "不认识的人":
            return kind, "有人来过（没认出是谁）"
        return kind, f"有人来过（认出：{face}）"
    face_count = event.get("faceCount")
    person_count = event.get("personCount")
    try:
        face_count = int(face_count) if face_count is not None else None
    except Exception:
        face_count = None
    try:
        person_count = int(person_count) if person_count is not None else None
    except Exception:
        person_count = None
    if face_count is not None and face_count > 0:
        return kind, "有脸但没认出来"
    if person_count is not None and person_count > 0:
        return kind, "有人来过（没看清脸）"
    return kind, ""


def _clock(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0).strftime("%H:%M")


def _date_label(ts_ms: int, today: datetime) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0)
    if dt.date() == today.date():
        return "今天"
    return f"{dt.month}月{dt.day}日"


def build_brief(events: list[dict[str, Any]],
                window_hours: float = 12.0,
                max_items: int = 6,
                resolver: Callable[[str], str] | None = None,
                now_ms: int | None = None) -> str:
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    try:
        window_ms = max(60_000, int(float(window_hours) * 3600 * 1000))
    except Exception:
        window_ms = 12 * 3600 * 1000
    start_ms = now_ms - window_ms
    end_ms = now_ms + 5 * 60 * 1000     # 容忍手机与电脑几秒钟的时钟差

    kept: list[dict[str, Any]] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        try:
            ts = int(event.get("time") or 0)
        except Exception:
            continue
        if ts < start_ms or ts > end_ms:
            continue
        kept.append(event)
    if not kept:
        return ""
    kept.sort(key=lambda e: int(e.get("time") or 0))

    video_count = sum(1 for e in kept if str(e.get("kind") or "video").lower() != "audio")
    audio_count = sum(1 for e in kept if str(e.get("kind") or "").lower() == "audio")

    segments: list[dict[str, Any]] = []
    for event in kept:
        kind, text = _conclusion(event, resolver)
        if not text:
            continue
        ts = int(event.get("time") or 0)
        if (segments
                and segments[-1]["kind"] == kind
                and segments[-1]["text"] == text
                and ts - segments[-1]["last_ts"] <= MERGE_GAP_MS):
            segments[-1]["last_ts"] = ts
            segments[-1]["count"] += 1
        else:
            segments.append({
                "kind": kind,
                "text": text,
                "start_ts": ts,
                "last_ts": ts,
                "count": 1,
            })

    today = datetime.fromtimestamp(now_ms / 1000.0)
    count_parts: list[str] = []
    if video_count:
        count_parts.append(f"{video_count} 段录像")
    if audio_count:
        count_parts.append(f"{audio_count} 段录音")
    count_text = "共 " + "、".join(count_parts) if count_parts else ""

    if not segments:
        if count_text:
            return f"{count_text}，但没有可用的识别结论"
        return ""

    try:
        limit = max(1, int(max_items))
    except Exception:
        limit = 6
    extra = 0
    shown = segments
    if len(segments) > limit:
        extra = len(segments) - limit
        shown = segments[-limit:]

    parts: list[str] = []
    for i, seg in enumerate(shown):
        start_s = _clock(seg["start_ts"])
        end_s = _clock(seg["last_ts"])
        if start_s == end_s:
            stamp = start_s
        else:
            stamp = f"{start_s}–{end_s}"
        if i == 0:
            prefix = _date_label(seg["start_ts"], today)
            parts.append(f"{prefix} {stamp} {seg['text']}")
        else:
            parts.append(f"{stamp} {seg['text']}")

    body = "；".join(parts)
    if extra:
        body = f"另有 {extra} 条更早的记录；" + body
    if count_text:
        body = f"{body}；{count_text}"
    return body
