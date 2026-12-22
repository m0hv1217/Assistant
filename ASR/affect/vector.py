#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AudioStateVector —— 语音情感 + 转写 状态向量

设计原则（对称 CV 的 VisualStateVector）：
    1. 可解释：每一维都能映射回"声音里发生了什么"
    2. 低风险：给 LLM 现象，不给绝对结论
    3. 时间维度：带 timestamp / seq，为时序分析提供基础
    4. 可序列化：能直接转 dict 供 SSE 推送
    5. 解耦：只定义数据结构，不依赖 sherpa-onnx 或 SenseVoice

关于 SenseVoice 输出的标签格式：
    SenseVoice 输出的 emotion / event / lang 都带 <|...|> 包裹：
        emotion = '<|NEUTRAL|>' / '<|HAPPY|>' / ...
        event   = '<|Speech|>' / '<|BGM|>' / ...
        lang    = '<|zh|>'
    本模块的 set_emotion_from_raw / set_events_from_raw 会自动剥离标签。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Optional


# ============================================================
# 常量
# ============================================================

EMOTION_LABELS = [
    "neutral",
    "happy",
    "sad",
    "angry",
    "surprised",
    "fearful",
    "disgusted",
]

# SenseVoice 情绪标签（不含 <|...|>）→ 我们的字段名
RAW_EMOTION_MAP = {
    "NEUTRAL":   "neutral",
    "HAPPY":     "happy",
    "SAD":       "sad",
    "ANGRY":     "angry",
    "SURPRISED": "surprised",
    "FEARFUL":   "fearful",
    "DISGUSTED": "disgusted",
    # 兼容别称
    "SURPRISE":  "surprised",
    "FEAR":      "fearful",
    "DISGUST":   "disgusted",
    "EMO_UNKNOWN": "neutral",
}

EVENT_LABELS = [
    "has_speech",
    "has_laughter",
    "has_cough",
    "has_sneeze",
    "has_applause",
    "has_bgm",
    "has_crying",
]

# SenseVoice 事件标签（不含 <|...|>）→ 我们的字段名
RAW_EVENT_MAP = {
    "Speech":   "has_speech",
    "Laughter": "has_laughter",
    "Cough":    "has_cough",
    "Sneeze":   "has_sneeze",
    "Applause": "has_applause",
    "BGM":      "has_bgm",
    "Crying":   "has_crying",
}

EMOTION_CN = {
    "neutral":   "中性",
    "happy":     "高兴",
    "sad":       "悲伤",
    "angry":     "愤怒",
    "surprised": "惊讶",
    "fearful":   "恐惧",
    "disgusted": "厌恶",
}


# ============================================================
# 标签解析工具
# ============================================================

def _strip_tag(raw: str) -> str:
    """
    剥离 SenseVoice 输出的 <|...|> 标签。

    示例：
        '<|NEUTRAL|>'  → 'NEUTRAL'
        '<|Speech|>'   → 'Speech'
        '<|zh|>'       → 'zh'
        'NEUTRAL'      → 'NEUTRAL'（无标签时原样返回）
        ''             → ''
    """
    if not raw:
        return ""
    s = raw.strip()
    if s.startswith("<|") and s.endswith("|>"):
        s = s[2:-2]
    return s.strip()


def _strip_all_tags(raw: str) -> list[str]:
    """
    剥离并拆分可能包含多个 <|...|> 标签的字符串。

    示例：
        '<|Speech|><|Laughter|>'  → ['Speech', 'Laughter']
        '<|Speech|>'              → ['Speech']
        'Speech'                  → ['Speech']
    """
    if not raw:
        return []
    s = raw.strip()
    out = []
    # 逐个提取 <|...|>
    while "<|" in s and "|>" in s:
        start = s.find("<|")
        end = s.find("|>", start)
        if end == -1:
            break
        tag = s[start + 2:end].strip()
        if tag:
            out.append(tag)
        s = s[end + 2:]
    # 剩余非标签部分
    s = s.strip()
    if s:
        out.append(s)
    return out


# ============================================================
# 主数据结构
# ============================================================

@dataclass
class AudioStateVector:
    """一段音频的情感 + 转写状态向量。"""

    # ---------- 元信息 ----------
    timestamp: float = field(default_factory=time.time)
    seq: int = 0
    duration_sec: float = 0.0
    confidence: float = 0.0
    raw_emotion: str = ""
    raw_event: str = ""

    # ---------- 转写文本 ----------
    text: str = ""

    # ---------- 7 类离散情绪 ----------
    neutral: float = 0.0
    happy: float = 0.0
    sad: float = 0.0
    angry: float = 0.0
    surprised: float = 0.0
    fearful: float = 0.0
    disgusted: float = 0.0

    # ---------- 3 个连续维度 ----------
    valence: float = 0.0
    arousal: float = 0.0
    dominance: float = 0.5

    # ---------- 音频事件 ----------
    has_speech: bool = True
    has_laughter: bool = False
    has_cough: bool = False
    has_sneeze: bool = False
    has_applause: bool = False
    has_bgm: bool = False
    has_crying: bool = False

    # ---------- 派生 ----------
    dominant_emotion: str = "neutral"
    emotional_intensity: float = 0.0

    # ========================================================
    # 派生特征计算
    # ========================================================

    def compute_derived(self) -> "AudioStateVector":
        probs = {e: getattr(self, e) for e in EMOTION_LABELS}
        self.dominant_emotion = max(probs, key=probs.get)

        positive = self.happy + self.surprised * 0.3
        negative = (self.sad + self.angry
                    + self.fearful + self.disgusted)
        self.valence = _clip(positive - negative, -1.0, 1.0)

        high_arousal = (self.angry + self.surprised
                        + self.fearful + self.happy * 0.5)
        low_arousal = self.sad + self.neutral * 0.5
        self.arousal = _clip01(0.5 + 0.5 * (high_arousal - low_arousal))

        self.dominance = _clip01(
            0.5
            + self.angry * 0.8
            + self.happy * 0.4
            - self.sad * 0.6
            - self.fearful * 0.7
        )

        self.emotional_intensity = _clip01(1.0 - self.neutral)

        return self

    # ========================================================
    # 从 SenseVoice 原始输出设置情绪 / 事件
    # ========================================================

    def set_emotion_from_raw(self, raw_label: str, confidence: float = 0.8):
        """
        从 SenseVoice 的原始标签设置 one-hot 情绪。

        自动剥离 <|...|> 标签：
            '<|NEUTRAL|>' → 'NEUTRAL' → neutral
            '<|HAPPY|>'   → 'HAPPY'   → happy
        """
        self.raw_emotion = raw_label or ""

        # 剥离 <|...|>
        cleaned = _strip_tag(raw_label)
        key = RAW_EMOTION_MAP.get(cleaned.upper(), "neutral")

        # 清空所有类别
        for e in EMOTION_LABELS:
            setattr(self, e, 0.0)
        # 命中的置 1.0
        setattr(self, key, 1.0)
        self.confidence = confidence

    def set_events_from_raw(self, raw_event: str):
        """
        从 SenseVoice 的原始事件字符串设置事件标记。

        自动剥离 <|...|> 标签，且支持多标签：
            '<|Speech|>'             → has_speech = True
            '<|Speech|><|Laughter|>' → has_speech + has_laughter = True
            '<|BGM|>'                → has_bgm = True
        """
        self.raw_event = raw_event or ""

        # 清空
        for field_name in EVENT_LABELS:
            setattr(self, field_name, False)

        # 提取所有标签
        tags = _strip_all_tags(raw_event)
        if not tags:
            # 无标签且无内容 → 默认 speech
            self.has_speech = True
            return

        matched = False
        for tag in tags:
            field_name = RAW_EVENT_MAP.get(tag)
            if field_name is None:
                # 大小写不敏感尝试
                for k, v in RAW_EVENT_MAP.items():
                    if k.lower() == tag.lower():
                        field_name = v
                        break
            if field_name is not None:
                setattr(self, field_name, True)
                matched = True

        if not matched:
            # 有标签但都不认识 → 默认 speech
            self.has_speech = True

    # ========================================================
    # 序列化
    # ========================================================

    def to_dict(self) -> dict:
        return asdict(self)

    def to_event(self, extra: Optional[dict] = None) -> dict:
        d = {
            "type": "audio_affect",
            "seq": self.seq,
            "timestamp": _fmt_ts(self.timestamp),
            "duration_sec": round(self.duration_sec, 2),
            "text": self.text,
            "emotion": self.dominant_emotion,
            "valence": round(self.valence, 3),
            "arousal": round(self.arousal, 3),
            "dominance": round(self.dominance, 3),
            "intensity": round(self.emotional_intensity, 3),
            "confidence": round(self.confidence, 3),
            "events": self.active_events(),
            "top_emotions": self.top_emotions(3, threshold=0.05),
        }
        if extra:
            d.update(extra)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "AudioStateVector":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in d.items() if k in valid}
        return cls(**filtered)

    # ========================================================
    # 便捷访问
    # ========================================================

    def get_emotion(self, label: str) -> float:
        if label not in EMOTION_LABELS:
            raise KeyError(f"未知的情绪标签: {label}")
        return getattr(self, label)

    def emotion_vector(self) -> list[float]:
        return [getattr(self, e) for e in EMOTION_LABELS]

    def active_events(self) -> list[str]:
        out = []
        for f in EVENT_LABELS:
            if getattr(self, f):
                out.append(f[4:])
        return out

    def top_emotions(self, n: int = 3,
                     threshold: float = 0.1) -> list[list]:
        pairs = [(e, getattr(self, e)) for e in EMOTION_LABELS]
        pairs = [(e, v) for e, v in pairs if v >= threshold]
        pairs.sort(key=lambda x: x[1], reverse=True)
        return [[e, round(v, 3)] for e, v in pairs[:n]]

    # ========================================================
    # 有效性判断
    # ========================================================

    def is_empty(self) -> bool:
        import math
        if self.confidence <= 0.01:
            return True
        if self.duration_sec <= 0.0:
            return True
        if all(getattr(self, e) < 0.01 for e in EMOTION_LABELS):
            return True
        for e in EMOTION_LABELS:
            v = getattr(self, e)
            if isinstance(v, float) and math.isnan(v):
                return True
        return False

    # ========================================================
    # 描述
    # ========================================================

    def summary(self) -> str:
        parts = [
            f"seq={self.seq}",
            f"dur={self.duration_sec:.1f}s",
            f"emo={self.dominant_emotion}({EMOTION_CN.get(self.dominant_emotion, '?')})",
            f"v={self.valence:+.2f}",
            f"a={self.arousal:.2f}",
        ]
        if self.text:
            t = self.text if len(self.text) <= 40 else self.text[:37] + "..."
            parts.append(f'text="{t}"')
        events = self.active_events()
        if events:
            parts.append(f"events={','.join(events)}")
        return "  ".join(parts)


# ============================================================
# 工具函数
# ============================================================

def _clip(v: float, lo: float, hi: float) -> float:
    return float(max(lo, min(hi, v)))


def _clip01(v: float) -> float:
    return _clip(v, 0.0, 1.0)


def _fmt_ts(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def empty_vector(seq: int = 0, timestamp: Optional[float] = None) -> AudioStateVector:
    return AudioStateVector(
        timestamp=timestamp if timestamp is not None else time.time(),
        seq=seq,
        confidence=0.0,
    )


def make_vector(raw_emotion: str = "",
                raw_event: str = "",
                confidence: float = 0.8,
                duration_sec: float = 0.0,
                seq: int = 0,
                text: str = "") -> AudioStateVector:
    """便捷构造：从 SenseVoice 原始输出直接生成完整向量。"""
    v = AudioStateVector(
        timestamp=time.time(),
        seq=seq,
        duration_sec=duration_sec,
        text=text or "",
    )
    v.set_emotion_from_raw(raw_emotion, confidence=confidence)
    v.set_events_from_raw(raw_event)
    v.compute_derived()
    return v