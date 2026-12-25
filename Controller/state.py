#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
WorldState —— 控制器内部维护的"当前世界状态"

设计：
    - 各路事件只更新状态，不触发 LLM
    - 状态是"最新快照"（覆盖式），不是累积历史
    - 触发 LLM 的逻辑在 controller.py 里
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class WorldState:
    """当前世界状态快照"""

    # ---- 视觉 ----
    present_persons: list[dict] = field(default_factory=list)
    visual_affect: Optional[dict] = None
    visual_affect_ts: float = 0.0

    # ---- 语音 ----
    last_user_utterance: str = ""
    last_utterance_ts: float = 0.0

    # ---- 说话人（P1 融合用）----
    speaker_name: str = ""
    speaker_similarity: float = 0.0
    speaker_confident: bool = False
    speaker_person_id: Optional[int] = None
    speaker_ts: float = 0.0
    audio_affect: Optional[dict] = None
    audio_affect_ts: float = 0.0

    # ---- 时间戳 ----
    last_cv_ts: float = 0.0
    last_asr_ts: float = 0.0

    # ---- 线程安全 ----
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ========================================================
    # 更新方法
    # ========================================================

    def update_from_cv(self, event: dict):
        with self._lock:
            now = time.time()
            self.last_cv_ts = now

            faces = event.get("faces", [])
            self.present_persons = [
                {
                    "name": f.get("name"),
                    "is_known": f.get("is_known", False),
                    "similarity": f.get("similarity", 0.0),
                    "gender": f.get("gender", "?"),
                    "age": f.get("age", 0),
                    "is_live": f.get("is_live", True),
                    "bbox": f.get("bbox"),
                }
                for f in faces
            ]

            affect = event.get("affect")
            if affect:
                self.visual_affect = affect
                self.visual_affect_ts = now

    def update_from_asr_final(self, event: dict):
        with self._lock:
            now = time.time()
            self.last_asr_ts = now
            text = event.get("text", "").strip()
            if text:
                self.last_user_utterance = text
                self.last_utterance_ts = now

            # 声纹：ASR 的 final 都带 speaker（可能为空 dict）
            # C2d：每次 final 都重算「这句话是谁说的」——只有 is_confident=true 且
            # 带 person_id 才填；未识别 / 不自信 / 没带 person_id 一律 None，
            # 免得把上一位说话人的音色绑定套到当前这句上。
            self.speaker_person_id = None
            spk = event.get("speaker") or {}
            if isinstance(spk, dict) and spk.get("speaker"):
                self.speaker_name = str(spk.get("speaker"))
                self.speaker_similarity = float(spk.get("similarity") or 0.0)
                self.speaker_confident = bool(spk.get("is_confident", False))
                pid = spk.get("person_id")
                if self.speaker_confident and pid not in (None, "", 0, "0"):
                    try:
                        self.speaker_person_id = int(pid)
                    except (TypeError, ValueError):
                        self.speaker_person_id = None
                self.speaker_ts = now

    def update_from_audio_affect(self, event: dict):
        with self._lock:
            now = time.time()
            self.audio_affect = {
                "emotion": event.get("emotion", "neutral"),
                "valence": event.get("valence", 0.0),
                "arousal": event.get("arousal", 0.0),
                "dominance": event.get("dominance", 0.5),
                "intensity": event.get("intensity", 0.0),
                "events": event.get("events", []),
                "text": event.get("text", ""),
            }
            self.audio_affect_ts = now

    # ========================================================
    # 读取快照
    # ========================================================

    def snapshot(self) -> dict:
        with self._lock:
            now = time.time()
            return {
                "present_persons": list(self.present_persons),
                "faces_age": (now - self.last_cv_ts if self.last_cv_ts else None),
                "speaker": ({
                    "name": self.speaker_name,
                    "similarity": self.speaker_similarity,
                    "confident": self.speaker_confident,
                    "person_id": self.speaker_person_id,
                } if self.speaker_name else None),
                "speaker_age": (now - self.speaker_ts if self.speaker_ts else None),
                "visual_affect": dict(self.visual_affect) if self.visual_affect else None,
                "visual_affect_age": (now - self.visual_affect_ts
                                       if self.visual_affect_ts else None),
                "last_user_utterance": self.last_user_utterance,
                "last_utterance_age": (now - self.last_utterance_ts
                                        if self.last_utterance_ts else None),
                "audio_affect": dict(self.audio_affect) if self.audio_affect else None,
                "audio_affect_age": (now - self.audio_affect_ts
                                      if self.audio_affect_ts else None),
            }

    def current_speaker_person_id(self) -> Optional[int]:
        """当前这句话的说话人档案编号；未识别或不自信时为 None（C2d 播报点用）。"""
        with self._lock:
            return self.speaker_person_id if self.speaker_confident else None

    def clear(self):
        with self._lock:
            self.present_persons = []
            self.visual_affect = None
            self.visual_affect_ts = 0.0
            self.last_user_utterance = ""
            self.last_utterance_ts = 0.0
            self.speaker_name = ""
            self.speaker_similarity = 0.0
            self.speaker_confident = False
            self.speaker_person_id = None
            self.speaker_ts = 0.0
            self.audio_affect = None
            self.audio_affect_ts = 0.0