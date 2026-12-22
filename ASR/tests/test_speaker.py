#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SpeakerExtractor + SpeakerRegistry 测试

用法：
    cd /d "E:\\...\\Assistant\\ASR"
    python tests\\test_speaker.py

    # 自定义模型
    python tests\\test_speaker.py --model models\\model_speaker\\3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx

    # 指定测试音频
    python tests\\test_speaker.py --wav path\\to\\audio.wav
"""
from __future__ import annotations

import argparse
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from speaker.extractor import SpeakerExtractor
from speaker.registry import SpeakerRegistry


DEFAULT_MODEL = "models/model_speaker/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
DEFAULT_TEST_DIR = "models/sensevoice/test_wavs"
TEST_DATA_DIR = "data/speaker_test"   # 临时注册库


def load_wav(path: Path) -> tuple[np.ndarray, int]:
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
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--wav", default=None)
    parser.add_argument("--test-dir", default=DEFAULT_TEST_DIR)
    parser.add_argument("--data-dir", default=TEST_DATA_DIR)
    args = parser.parse_args()

    model_path = Path(args.model)
    if not model_path.exists():
        print(f"[错误] 模型不存在: {model_path}")
        return 1

    print("=" * 78)
    print(" 声纹提取 + 匹配 测试")
    print("=" * 78)
    print(f" 模型: {model_path.name}")

    # ---- 1. 加载 extractor ----
    ext = SpeakerExtractor(model_path=model_path)
    # 触发加载
    dummy = np.zeros(16000, dtype=np.int16)   # 1 秒静音
    _ = ext.extract(dummy)
    if not ext.is_loaded:
        print("[错误] extractor 加载失败")
        return 1
    print(f" embedding 维度: {ext.embedding_dim}")

    # ---- 2. 收集测试音频 ----
    test_dir = Path(args.test_dir)
    if args.wav:
        wavs = [Path(args.wav)]
    elif test_dir.exists():
        wavs = sorted(test_dir.glob("*.wav"))
    else:
        print(f"[错误] 找不到测试音频目录: {test_dir}")
        return 1

    if not wavs:
        print(f"[错误] 目录里没有 wav: {test_dir}")
        return 1

    print(f"\n 测试音频 ({len(wavs)} 个):")
    for w in wavs:
        print(f"   - {w.name}")

    # ---- 3. 提取所有音频的声纹 ----
    print("\n" + "=" * 78)
    print(" [1] 提取所有音频的声纹")
    print("=" * 78)

    embeddings = {}
    for w in wavs:
        try:
            samples, sr = load_wav(w)
            if sr != 16000:
                print(f"   [跳过] {w.name}: 采样率 {sr} != 16000")
                continue
            emb = ext.extract(samples)
            if emb is None:
                print(f"   [失败] {w.name}: 提取返回 None")
                continue
            embeddings[w.name] = emb
            print(f"   ✓ {w.name:<25s}  "
                  f"dur={len(samples) / 16000:.2f}s  "
                  f"emb_norm={np.linalg.norm(emb):.3f}")
        except Exception as e:
            print(f"   ✗ {w.name}: {type(e).__name__}: {e}")

    if len(embeddings) < 2:
        print("\n 音频数 < 2，无法对比相似度")
        return 1

    # ---- 4. 两两相似度矩阵 ----
    print("\n" + "=" * 78)
    print(" [2] 两两相似度（cosine）")
    print("=" * 78)

    names = list(embeddings.keys())
    print(f"\n {'':<25s}", end="")
    for n in names:
        short = n[:10].ljust(10)
        print(f" {short}", end="")
    print()

    for ni in names:
        print(f" {ni[:25]:<25s}", end="")
        for nj in names:
            sim = float(np.dot(embeddings[ni], embeddings[nj]))
            print(f" {sim:>10.4f}", end="")
        print()

    # ---- 5. 注册 + 匹配（自匹配验证）----
    print("\n" + "=" * 78)
    print(" [3] 注册 + 匹配测试")
    print("=" * 78)

    data_dir = Path(args.data_dir)
    if data_dir.exists():
        import shutil
        shutil.rmtree(data_dir)
    reg = SpeakerRegistry(data_dir=data_dir)

    # 注册前 N-1 个，用最后 1 个测试
    train_names = names[:-1] if len(names) > 1 else names
    test_name = names[-1]

    for n in train_names:
        reg.register(name=n, embedding=embeddings[n])

    print(f"\n 已注册 {len(train_names)} 人:")
    for r in reg.list_persons():
        print(f"   - {r.name}  ({r.num_samples} 样本)")

    # 匹配测试
    print(f"\n 用 '{test_name}' 查询（未注册）:")
    result = reg.match(embeddings[test_name])
    print(f"   → name={result.name}  sim={result.similarity:.4f}  "
          f"known={result.is_known}  confident={result.is_confident}")

    # 用已注册的人自己查询
    if train_names:
        print(f"\n 用 '{train_names[0]}' 自己查询（已注册）:")
        result = reg.match(embeddings[train_names[0]])
        print(f"   → name={result.name}  sim={result.similarity:.4f}  "
              f"known={result.is_known}  confident={result.is_confident}")

    # ---- 6. 统计 ----
    print("\n" + "=" * 78)
    print(" [4] 统计")
    print("=" * 78)
    print(f" extractor: {ext.stats()}")
    print(f" registry:  {reg.stats()}")

    # 清理
    import shutil
    if data_dir.exists():
        shutil.rmtree(data_dir)
        print(f"\n [清理] 删除测试库: {data_dir}")

    print()
    print("=" * 78)
    print(" 完成")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())