#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AudioAffectExtractor + AudioStateVector 测试

用法：
    cd /d "E:\...\Assistant\ASR"
    python tests\test_audio_affect.py
    python tests\test_audio_affect.py --wav "path\to\audio.wav"
    python tests\test_audio_affect.py --model-dir models\sensevoice
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import wave
from pathlib import Path

# 让 affect 包可导入（把 ASR/ 加入 sys.path）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from affect.extractor import AudioAffectExtractor
from affect.vector import AudioStateVector, make_vector, empty_vector


def load_wav(path: Path, target_sr: int = 16000):
    """读 wav 文件，返回 (int16 样本, 采样率)"""
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        n_ch = w.getnchannels()
        data = w.readframes(w.getnframes())
    samples = np.frombuffer(data, dtype=np.int16)
    if n_ch > 1:
        samples = samples.reshape(-1, n_ch).mean(axis=1).astype(np.int16)
    return samples, sr


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--model-dir",
        default=str(Path(__file__).resolve().parent.parent
                    / "models" / "sensevoice"),
        help="SenseVoice 模型目录",
    )
    parser.add_argument("--wav", default=None,
                        help="测试 wav 文件（默认用模型自带的 test_wavs/zh.wav）")
    args = parser.parse_args()

    model_dir = Path(args.model_dir)
    if not model_dir.exists():
        print(f"[错误] 模型目录不存在: {model_dir}")
        return 1

    # 选测试音频
    wav_path = Path(args.wav) if args.wav else (model_dir / "test_wavs" / "zh.wav")
    if not wav_path.exists():
        print(f"[错误] 测试音频不存在: {wav_path}")
        return 1

    samples, sr = load_wav(wav_path)

    print("=" * 78)
    print(" AudioAffectExtractor 测试")
    print("=" * 78)
    print(f" 模型: {model_dir}")
    print(f" 音频: {wav_path.name}  ({len(samples) / sr:.2f}s @ {sr}Hz)")

    # ---- 阶段 1: AudioStateVector 单元自测 ----
    print()
    print("=" * 78)
    print(" [1/2] AudioStateVector 单元自测")
    print("=" * 78)
    for emo in ["HAPPY", "ANGRY", "SAD", "NEUTRAL", "FEARFUL"]:
        v = make_vector(raw_emotion=emo, raw_event="Speech",
                        confidence=0.8, duration_sec=2.0, seq=1)
        print(f"  {emo:<10s} → {v.summary()}")

    # ---- 阶段 2: 流式送入 wav ----
    print()
    print("=" * 78)
    print(" [2/2] 流式送入测试音频")
    print("=" * 78)

    ext = AudioAffectExtractor(model_dir=model_dir, sample_rate=sr)

    chunk = int(0.1 * sr)
    print(f" 每块 {chunk} 样本（100ms），共 {len(samples) // chunk} 块")
    print()
    print(f" {'块#':<6} {'缓冲(s)':<10} {'结果'}")
    print("-" * 78)

    results = []
    t_start = time.time()
    for i in range(0, len(samples), chunk):
        piece = samples[i:i + chunk]
        v = ext.feed(piece)
        buf_sec = ext.buffer_seconds
        if v is not None:
            results.append(v)
            print(f" {i // chunk:<6} {buf_sec:<10.2f} {v.summary()}")
        else:
            if (i // chunk) % 5 == 0:
                print(f" {i // chunk:<6} {buf_sec:<10.2f} [累积中]")

    # 强制对尾部做推理
    v_tail = ext.force_infer()
    if v_tail is not None:
        results.append(v_tail)
        print(f" {'tail':<6} {0.0:<10.2f} {v_tail.summary()}")

    elapsed = time.time() - t_start

    # ---- 汇总 ----
    print()
    print("=" * 78)
    print(f" 共产出 {len(results)} 个向量，耗时 {elapsed:.2f}s")
    print("=" * 78)
    for i, v in enumerate(results):
        print(f"   [{i}] {v.summary()}")
        print(f"        events: {v.active_events()}")
        print(f"        top_emotions: {v.top_emotions(3)}")

    print()
    print(f" [统计] {ext.stats()}")

    # SSE 事件示例
    if results:
        print()
        print("=" * 78)
        print(" SSE 事件格式示例")
        print("=" * 78)
        evt = results[0].to_event(extra={"session_id": "demo123"})
        print(json.dumps(evt, ensure_ascii=False, indent=2, default=str))

    print()
    print("[完成]")
    return 0


if __name__ == "__main__":
    sys.exit(main())