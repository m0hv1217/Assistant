#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""单独调用 ASR：喂一段音频，或对着麦克风说一句，打印识别文本（支持意大利语等多语种）。

为什么单独一个脚本：
    项目主链路是"流式 x-asr（中/英）"，它不认意大利语。这个脚本用 sherpa-onnx 的
    **离线 Whisper 多语种模型**（支持 90+ 语言，含 it），只做"整段识别"，不碰主链路。

用法
----
  # 对着麦克风说 8 秒，意大利语
  python ASR\\utils\\transcribe.py --mic --seconds 8 --lang it

  # 转一个录音文件（语言自动识别）
  python ASR\\utils\\transcribe.py --audio D:\\test\\italiano.wav

  # 指定语言与模型目录、换采样率
  python ASR\\utils\\transcribe.py --mic --lang it --model ASR\\models\\sherpa-onnx-whisper-small

参数
----
  --audio PATH   音频文件（wav/flac，任意采样率；内部自动转 16 kHz 单声道）
  --mic          从麦克风录一段（与 --audio 二选一）
  --device-id N  麦克风编号（默认按项目配置的 mic_device_name 找，找不到用系统默认）
  --seconds N    录音时长（默认 8 秒）
  --lang LANG    语言代码，如 it / en / zh（留空 = 自动判定）
  --model DIR    Whisper 模型目录（默认 ASR/models/sherpa-onnx-whisper-small）
  --threads N    推理线程数（默认 8）

输出
----
  一行 JSON（含 text / lang / audio_sec / infer_sec / rtf），外加人读的摘要。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = ROOT / "ASR" / "models" / "sherpa-onnx-whisper-small"
SR = 16000


def log(msg: str) -> None:
    print(f"[asr] {msg}", file=sys.stderr, flush=True)


def pick_model_files(model_dir: Path) -> tuple[Path, Path, Path]:
    """在模型目录里找 encoder / decoder / tokens（兼容 int8 与非 int8）。"""
    def find(*pats):
        for pat in pats:
            for p in sorted(model_dir.glob(pat)):
                return p
        return None

    enc = find("*-encoder.int8.onnx", "*encoder*.onnx")
    dec = find("*-decoder.int8.onnx", "*decoder*.onnx")
    tok = find("*-tokens.txt", "*tokens*.txt")
    missing = [n for n, p in (("encoder", enc), ("decoder", dec), ("tokens", tok)) if p is None]
    if missing:
        raise FileNotFoundError(f"{model_dir} 缺少 {', '.join(missing)}；现有：{[p.name for p in model_dir.glob('*')][:8]}")
    return enc, dec, tok


def build_recognizer(model_dir: Path, lang: str, threads: int):
    """sherpa-onnx 1.13 的 Python 侧用工厂方法，不能直接传 config 对象。"""
    import sherpa_onnx

    enc, dec, tok = pick_model_files(model_dir)
    return sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=str(enc),
        decoder=str(dec),
        tokens=str(tok),
        language=(lang or ""),        # 留空 = 让 Whisper 自动判定语言
        task="transcribe",
        num_threads=int(threads),
        decoding_method="greedy_search",
        provider="cpu",
    )


def read_audio_file(path: Path):
    """读任意 wav/flac → mono float32 @16k。"""
    import numpy as np
    import soundfile as sf

    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data.mean(axis=1) if data.shape[1] > 1 else data[:, 0]
    if sr != SR:
        # 线性重采样（够用，不引 scipy）
        n = int(round(len(mono) * SR / sr))
        idx = np.linspace(0, len(mono) - 1, n)
        mono = np.interp(idx, np.arange(len(mono)), mono).astype("float32")
        sr = SR
    return mono, sr


def record_mic(seconds: float, device_id: int | None):
    import numpy as np
    import sounddevice as sd

    frames = int(SR * seconds)
    dev = device_id
    log(f"录音 {seconds:.1f} 秒（设备 {dev if dev is not None else '默认'}）… 现在请说话")
    rec = sd.rec(frames, samplerate=SR, channels=1, dtype="float32", device=dev)
    sd.wait()
    log("录音结束，开始识别…")
    return np.asarray(rec).reshape(-1).astype("float32"), SR


def resolve_mic(cfg_name: str) -> int | None:
    """按项目配置里的名字片段找麦克风（与运行时同一条规则），找不到返回 None。"""
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        want = (cfg_name or "").strip()
        if want:
            for i, d in enumerate(devs):
                if d["max_input_channels"] > 0 and want in d["name"]:
                    return i
    except Exception as e:
        log(f"枚举麦克风失败（{type(e).__name__}），用系统默认")
    return None


def load_mic_name() -> str:
    try:
        import yaml
        cfg = ROOT / "config" / "asr.yaml"
        if cfg.is_file():
            return str((yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}).get("mic_device_name") or "")
    except Exception:
        pass
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--audio", default=None)
    ap.add_argument("--mic", action="store_true")
    ap.add_argument("--device-id", type=int, default=None)
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--lang", default="")
    ap.add_argument("--model", default=str(DEFAULT_MODEL))
    ap.add_argument("--threads", type=int, default=8)
    args = ap.parse_args()

    model_dir = Path(args.model)
    if not model_dir.is_absolute():
        model_dir = ROOT / model_dir
    if not model_dir.is_dir():
        log(f"模型目录不存在：{model_dir}")
        log("先下载：sherpa-onnx-whisper-small.tar.bz2 → 解压到 ASR/models/")
        return 2

    if args.audio:
        wav, _ = read_audio_file(Path(args.audio))
    elif args.mic:
        dev = args.device_id
        if dev is None:
            name = load_mic_name()
            dev = resolve_mic(name)
            if dev is not None:
                log(f"使用麦克风 [{dev}]（匹配配置里的「{name}」）")
        wav, _ = record_mic(args.seconds, dev)
    else:
        log("要么 --audio 给文件，要么 --mic 录音")
        return 2

    audio_sec = len(wav) / float(SR)
    if audio_sec < 0.4:
        log(f"音频太短（{audio_sec:.2f}s），跳过")
        return 3

    t0 = time.time()
    rec = build_recognizer(model_dir, args.lang, args.threads)
    log(f"模型就绪（{time.time() - t0:.1f}s），开始识别 {audio_sec:.1f}s 音频…")
    t1 = time.time()
    stream = rec.create_stream()
    stream.accept_waveform(SR, wav)
    rec.decode_stream(stream)
    infer = time.time() - t1
    text = (stream.result.text or "").strip()

    out = {
        "ok": bool(text),
        "text": text,
        "lang": stream.result.lang or args.lang or "auto",
        "audio_sec": round(audio_sec, 2),
        "infer_sec": round(infer, 2),
        "rtf": round(infer / audio_sec, 2) if audio_sec else None,
        "model": model_dir.name,
    }
    print(f"  识别结果：{text or '(空)'}", flush=True)
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0 if text else 4


if __name__ == "__main__":
    sys.exit(main())
