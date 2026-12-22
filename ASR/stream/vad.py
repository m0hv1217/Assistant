"""说话检测（VAD）：判断"这一段里到底有没有人在说话"。

为什么需要：原来断句只看音量（低于 −45 dBFS 就算静音），电视声、风扇、键盘
一响就被当成"还在说话"，或者反过来把轻声说话当成静音切掉。换成模型后按
"有没有人声"判断，安静环境之外也稳。

实现用 sherpa-onnx 自带的 VoiceActivityDetector + silero_vad.onnx；
模型缺失或加载失败时**自动退回音量判据**，绝不让服务起不来。
"""
from __future__ import annotations

import math
import os

import numpy as np


def chunk_dbfs(chunk) -> float:
    """一块 PCM(int16) 的分贝值；空块返回 -120。"""
    try:
        a = np.asarray(chunk).astype(np.float32)
        if a.size == 0:
            return -120.0
        rms = float(np.sqrt(np.mean(a * a)))
        if rms <= 1e-6:
            return -120.0
        return 20.0 * math.log10(max(rms, 1e-6) / 32768.0)
    except Exception:
        return -120.0


class SpeechGate:
    """按块判断"有没有人声"。vad 不可用时按音量兜底。"""

    def __init__(self, enable: bool = True, model_path: str = "",
                 threshold: float = 0.5, min_silence_sec: float = 0.25,
                 min_speech_sec: float = 0.25, sample_rate: int = 16000,
                 dbfs_floor: float = -45.0):
        self.dbfs_floor = float(dbfs_floor)
        self.mode = "energy"
        self._vad = None
        self._rest = np.zeros(0, dtype=np.float32)
        self._window = 512

        if not enable:
            print("[VAD] 说话检测：关闭（按音量判断）")
            return
        if not model_path or not os.path.isfile(model_path):
            print(f"[VAD] 找不到模型 {model_path}，退回音量判断")
            return
        try:
            import sherpa_onnx

            cfg = sherpa_onnx.VadModelConfig()
            cfg.silero_vad.model = model_path
            cfg.silero_vad.threshold = float(threshold)
            cfg.silero_vad.min_silence_duration = float(min_silence_sec)
            cfg.silero_vad.min_speech_duration = float(min_speech_sec)
            cfg.silero_vad.max_speech_duration = 10.0
            cfg.silero_vad.window_size = self._window
            cfg.sample_rate = int(sample_rate)
            self._vad = sherpa_onnx.VoiceActivityDetector(
                cfg, buffer_size_in_seconds=30)
            self.mode = "vad"
            print(f"[VAD] 说话检测：已加载模型（{os.path.basename(model_path)}，"
                  f"阈值 {threshold}）")
        except Exception as e:
            print(f"[VAD] 加载失败，退回音量判断：{type(e).__name__}: {e}")
            self._vad = None

    def is_speech(self, chunk) -> bool:
        """chunk 是 int16 单声道 16k PCM，长度任意。"""
        if self._vad is None:
            return chunk_dbfs(chunk) >= self.dbfs_floor

        a = np.asarray(chunk)
        if a.size == 0:
            return False
        if a.dtype != np.float32:
            a = a.astype(np.float32) / 32768.0
        else:
            a = a.astype(np.float32)

        buf = np.concatenate((self._rest, a)) if self._rest.size else a
        n = (len(buf) // self._window) * self._window
        for i in range(0, n, self._window):
            self._vad.accept_waveform(buf[i:i + self._window])
            while not self._vad.empty():
                self._vad.pop()
        self._rest = buf[n:].copy() if n < len(buf) else np.zeros(0, dtype=np.float32)
        try:
            return bool(self._vad.is_speech_detected())
        except Exception:
            return chunk_dbfs(chunk) >= self.dbfs_floor


def build_gate(cfg, base_dir: str = "") -> SpeechGate:
    """从 StreamConfig 造一个 SpeechGate；出错一律返回音量兜底版。"""
    try:
        enable = bool(getattr(cfg, "vad_enable", True))
        model = str(getattr(cfg, "vad_model", "") or "")
        if model and not os.path.isabs(model) and base_dir:
            model = os.path.join(base_dir, model)
        return SpeechGate(
            enable=enable,
            model_path=model,
            threshold=float(getattr(cfg, "vad_threshold", 0.5)),
            min_silence_sec=float(getattr(cfg, "vad_min_silence_sec", 0.25)),
            sample_rate=int(getattr(cfg, "sample_rate", 16000)),
        )
    except Exception as e:
        print(f"[VAD] 初始化异常，按音量判断：{type(e).__name__}: {e}")
        return SpeechGate(enable=False)
