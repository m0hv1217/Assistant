#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AudioAffectExtractor —— SenseVoice SER 封装（含音量门控 + 诊断 dump）
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import numpy as np

from .vector import AudioStateVector, make_vector


SENSEVOICE_LANGS = {"auto", "zh", "en", "yue", "ja", "ko"}


class AudioAffectExtractor:
    """SenseVoice SER 封装：从音频块提取 AudioStateVector"""

    MODEL_FILE = "model.int8.onnx"
    TOKENS_FILE = "tokens.txt"
    DEFAULT_CONFIDENCE = 0.8
    DEFAULT_MIN_DB = -50.0
    MIN_TEXT_LEN = 2

    HALLUCINATION_WORDS = {
        "我", "嗯", "啊", "哦", "是", "的", "了", "你", "他", "她",
        "哎", "诶", "唔", "呃", "哈", "嘛", "呀", "哇",
        "谢谢", "谢谢大家", "谢谢观看", "字幕", "请不吝点赞",
        "订阅", "转发", "打赏", "明镜", "点点", "栏目",
    }

    def __init__(self,
                 model_dir: str | Path,
                 sample_rate: int = 16000,
                 min_duration_sec: float = 1.5,
                 max_duration_sec: float = 5.0,
                 num_threads: int = 2,
                 language: str = "auto",
                 use_itn: bool = True,
                 enabled: bool = True,
                 min_audio_db: float = DEFAULT_MIN_DB,
                 filter_hallucination: bool = True,
                 debug_dump: bool = True):
        """
        debug_dump: 首次推理时打印 SenseVoice 原始输出字段（诊断用）
        """
        self.model_dir = Path(model_dir)
        self.sr = sample_rate
        self.min_duration_sec = min_duration_sec
        self.max_duration_sec = max_duration_sec
        self.num_threads = num_threads
        self.use_itn = use_itn
        self.enabled = enabled
        self.min_audio_db = min_audio_db
        self.filter_hallucination = filter_hallucination
        self.debug_dump = debug_dump

        self.language = self._normalize_language(language)

        self.min_samples = int(min_duration_sec * sample_rate)
        self.max_samples = int(max_duration_sec * sample_rate)

        self._recognizer = None
        self._init_failed = False
        self._debug_dumped = False

        self._buffer: list[np.ndarray] = []
        self._buffer_len = 0

        self.last_text: str = ""
        self.last_raw_emotion: str = ""
        self.last_raw_event: str = ""
        self.last_audio_db: float = -80.0

        self._seq = 0
        self.total_feeds = 0
        self.total_infers = 0
        self.total_failures = 0
        self.total_skipped_low_vol = 0
        self.total_skipped_hallucination = 0
        self.total_ms = 0.0

    # ========================================================
    # 工具
    # ========================================================

    @staticmethod
    def _normalize_language(lang: str) -> str:
        code = (lang or "auto").lower().strip()
        return code if code in SENSEVOICE_LANGS else "auto"

    @staticmethod
    def _calc_db(audio_int16: np.ndarray) -> float:
        if audio_int16 is None or len(audio_int16) == 0:
            return -80.0
        x = audio_int16.astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(x * x)))
        return max(-80.0, 20.0 * np.log10(rms + 1e-12))

    def _is_hallucination(self, text: str) -> bool:
        if not self.filter_hallucination:
            return False
        cleaned = text.strip().rstrip("。，、！？.?!,")
        if not cleaned:
            return True
        if cleaned in self.HALLUCINATION_WORDS:
            return True
        if len(cleaned) < self.MIN_TEXT_LEN and not any(
            c in text for c in "，。！？,.?!"
        ):
            return True
        return False

    # ========================================================
    # 初始化
    # ========================================================

    def _init_recognizer(self):
        if self._recognizer is not None or self._init_failed:
            return

        try:
            import sherpa_onnx
        except ImportError:
            print("[AudioAffect] sherpa_onnx 未安装")
            self._init_failed = True
            return

        model_path = self.model_dir / self.MODEL_FILE
        tokens_path = self.model_dir / self.TOKENS_FILE

        if not model_path.exists():
            print(f"[AudioAffect] 模型文件不存在: {model_path}")
            self._init_failed = True
            return
        if not tokens_path.exists():
            print(f"[AudioAffect] tokens 文件不存在: {tokens_path}")
            self._init_failed = True
            return

        print(f"[AudioAffect] 加载 SenseVoice "
              f"(threads={self.num_threads}, lang={self.language}, "
              f"window={self.min_duration_sec}-{self.max_duration_sec}s, "
              f"min_db={self.min_audio_db})...")

        try:
            t0 = time.time()
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_path),
                tokens=str(tokens_path),
                num_threads=self.num_threads,
                use_itn=self.use_itn,
                language=self.language,
            )
            print(f"[AudioAffect] SenseVoice 加载成功 "
                  f"(lang={self.language})，耗时 {time.time() - t0:.1f}s")
        except Exception as e:
            print(f"[AudioAffect] 加载失败: {type(e).__name__}: {e}")
            self._init_failed = True

    # ========================================================
    # 主接口
    # ========================================================

    def feed(self, audio_int16: np.ndarray) -> Optional[AudioStateVector]:
        self.total_feeds += 1
        if not self.enabled or self._init_failed:
            return None
        self._init_recognizer()
        if self._recognizer is None:
            return None
        if audio_int16 is None or len(audio_int16) == 0:
            return None

        self._buffer.append(audio_int16)
        self._buffer_len += len(audio_int16)

        if self._buffer_len < self.min_samples:
            return None

        audio = np.concatenate(self._buffer)
        self._buffer = []
        self._buffer_len = 0
        if len(audio) > self.max_samples:
            audio = audio[-self.max_samples:]
        return self._infer(audio)

    def force_infer(self) -> Optional[AudioStateVector]:
        if self._buffer_len == 0:
            return None
        audio = np.concatenate(self._buffer)
        self._buffer = []
        self._buffer_len = 0
        if len(audio) > self.max_samples:
            audio = audio[-self.max_samples:]
        return self._infer(audio)

    def reset(self):
        self._buffer = []
        self._buffer_len = 0

    # ========================================================
    # 推理
    # ========================================================

    def _infer(self, audio_int16: np.ndarray) -> Optional[AudioStateVector]:
        # ---- 1. 音量门控 ----
        db = self._calc_db(audio_int16)
        self.last_audio_db = db
        if self.min_audio_db is not None and db < self.min_audio_db:
            self.total_skipped_low_vol += 1
            return None

        # ---- 2. 推理 ----
        try:
            t0 = time.time()
            samples = audio_int16.astype(np.float32) / 32768.0
            stream = self._recognizer.create_stream()
            stream.accept_waveform(self.sr, samples)
            self._recognizer.decode_stream(stream)
            result = stream.result

            elapsed_ms = (time.time() - t0) * 1000
            self.total_ms += elapsed_ms
            self.total_infers += 1

            # ---- 2.5 诊断 dump（首次）----
            if self.debug_dump and not self._debug_dumped:
                self._debug_dumped = True
                self._dump_result(result)

            raw_emotion = _get_attr(result, "emotion", "")
            raw_event = _get_attr(result, "event", "")
            text = _get_attr(result, "text", "") or ""

            self.last_text = text
            self.last_raw_emotion = raw_emotion
            self.last_raw_event = raw_event

            # ---- 3. 空结果过滤 ----
            if not raw_emotion and not text.strip():
                return None

            # ---- 4. 幻觉过滤 ----
            if self._is_hallucination(text):
                self.total_skipped_hallucination += 1
                return None

            # ---- 5. 构造向量 ----
            self._seq += 1
            v = make_vector(
                raw_emotion=raw_emotion,
                raw_event=raw_event,
                confidence=self.DEFAULT_CONFIDENCE,
                duration_sec=len(audio_int16) / self.sr,
                seq=self._seq,
                text=text,
            )
            return v

        except Exception as e:
            self.total_failures += 1
            print(f"[AudioAffect] 推理失败: {type(e).__name__}: {e}")
            return None

    def _dump_result(self, result):
        """打印 SenseVoice 原始输出（诊断）"""
        print()
        print("=" * 78)
        print(" [AudioAffect] 首次推理结果 dump（诊断用）")
        print("=" * 78)
        print(f"  result 类型: {type(result).__name__}")
        try:
            attrs = [a for a in dir(result) if not a.startswith("_")]
            print(f"  可用属性: {attrs}")
        except Exception as e:
            print(f"  dir() 失败: {e}")

        for attr in ["text", "emotion", "event", "emo", "events",
                     "emotion_label", "emo_label", "lang", "language",
                     "tokens", "timestamps"]:
            try:
                val = getattr(result, attr, "<无此属性>")
                print(f"  {attr:<18s} = {val!r}")
            except Exception as e:
                print(f"  {attr:<18s} 读取异常: {e}")
        print("=" * 78)
        print()

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_infers) if self.total_infers > 0 else 0.0
        return {
            "enabled": self.enabled,
            "loaded": self._recognizer is not None,
            "init_failed": self._init_failed,
            "model_dir": str(self.model_dir),
            "language": self.language,
            "min_duration_sec": self.min_duration_sec,
            "max_duration_sec": self.max_duration_sec,
            "min_audio_db": self.min_audio_db,
            "buffered_samples": self._buffer_len,
            "total_feeds": self.total_feeds,
            "total_infers": self.total_infers,
            "total_failures": self.total_failures,
            "total_skipped_low_vol": self.total_skipped_low_vol,
            "total_skipped_hallucination": self.total_skipped_hallucination,
            "avg_ms": round(avg_ms, 1),
            "last_audio_db": round(self.last_audio_db, 1),
            "last_text": self.last_text,
            "last_raw_emotion": self.last_raw_emotion,
            "last_raw_event": self.last_raw_event,
        }

    def reset_stats(self):
        self.total_feeds = 0
        self.total_infers = 0
        self.total_failures = 0
        self.total_skipped_low_vol = 0
        self.total_skipped_hallucination = 0
        self.total_ms = 0.0

    @property
    def is_loaded(self) -> bool:
        return self._recognizer is not None

    @property
    def buffer_seconds(self) -> float:
        return self._buffer_len / self.sr


# ============================================================
# 工具
# ============================================================

def _get_attr(obj, name: str, default=""):
    val = getattr(obj, name, None)
    if val is None:
        aliases = {
            "emotion": ["emo", "emotion_label", "emo_label"],
            "event": ["events", "event_label", "audio_event"],
        }
        for alt in aliases.get(name, []):
            val = getattr(obj, alt, None)
            if val is not None:
                break
    if val is None:
        return default
    if isinstance(val, str):
        return val
    return str(val) if val is not None else default