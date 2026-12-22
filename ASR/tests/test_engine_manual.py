#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
直接测试 sherpa-onnx 引擎，排除采集问题
用模型自带的 test_wavs 验证
"""
import sys
import wave
from pathlib import Path

import numpy as np
import sherpa_onnx


def load_wav(path, target_sr=16000):
    with wave.open(str(path), "rb") as w:
        sr = w.getframerate()
        n_ch = w.getnchannels()
        data = w.readframes(w.getnframes())
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    if n_ch > 1:
        samples = samples.reshape(-1, n_ch).mean(axis=1)
    return samples, sr


def test_model(model_dir: Path, model_type: str):
    print()
    print("=" * 78)
    print(f" 测试: {model_dir.name}  model_type={model_type!r}")
    print("=" * 78)

    wav_dir = model_dir / "test_wavs"
    if not wav_dir.exists():
        print("  [跳过] 没有 test_wavs 目录")
        return

    # 打印 sherpa-onnx 版本
    try:
        print(f"  sherpa-onnx version: {sherpa_onnx.__version__}")
    except Exception:
        pass

    # 创建 recognizer
    try:
        kwargs = dict(
            tokens=str(model_dir / "tokens.txt"),
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            joiner=str(model_dir / "joiner.int8.onnx"),
            num_threads=2,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            enable_endpoint_detection=True,
            rule1_min_trailing_silence=2.4,
            rule2_min_trailing_silence=1.2,
            rule3_min_utterance_length=20.0,
        )
        if model_type:
            kwargs["model_type"] = model_type

        recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**kwargs)
        print(f"   recognizer 创建成功")
    except Exception as e:
        print(f"   recognizer 创建失败: {type(e).__name__}: {e}")
        return

    # 遍历测试 wav
    for wav in sorted(wav_dir.glob("*.wav")):
        try:
            samples, sr = load_wav(wav)
        except Exception as e:
            print(f"   {wav.name}: 读取失败 {e}")
            continue

        stream = recognizer.create_stream()

        # 模拟流式：每 100ms 送一次
        chunk = int(0.1 * sr)
        for i in range(0, len(samples), chunk):
            stream.accept_waveform(sr, samples[i:i + chunk])
            while recognizer.is_ready(stream):
                recognizer.decode_stream(stream)

        # 尾部填充
        tail = np.zeros(int(0.5 * sr), dtype=np.float32)
        stream.accept_waveform(sr, tail)
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)

        result = recognizer.get_result(stream)
        text = getattr(result, "text", "") or ""
        print(f"  {wav.name:<20s} → {text!r}")


def main():
    base = Path(__file__).resolve().parent.parent / "models"

    for name in ["nemotron-560ms", "nemotron-160ms"]:
        model_dir = base / name
        if not model_dir.exists():
            print(f"[跳过] {model_dir} 不存在")
            continue

        # 测试几种 model_type 组合
        for mt in ["nemo_transducer", None, "nemo_ctc"]:
            test_model(model_dir, mt)


if __name__ == "__main__":
    main()