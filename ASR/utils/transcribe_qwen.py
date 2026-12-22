#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""用 llama.cpp 的 Qwen3-ASR（GGUF）做多语种识别：麦克风或音频文件 → 文字。

和 ASR/utils/transcribe.py（Whisper 版）并列，两条路都只做"整段识别"，不动主链路。

为什么用它：
    Qwen3-ASR-1.7B 官方支持 30 种语言 + 22 种中文方言，**含意大利语**；
    公开基准（Fleurs 含 it）WER 4.90，比 Whisper-large-v3（5.27）还低。
    代价：模型 4.5 GB（含 mmproj），**放不进 4 GB 显存**，只能 CPU 跑（或部分上卡）。

用法
----
  # 麦克风说 8 秒（意大利语）
  python ASR\\utils\\transcribe_qwen.py --mic --seconds 8 --lang it

  # 转一个音频文件，让模型自己判语言
  python ASR\\utils\\transcribe_qwen.py --audio D:\\x.wav

  # 指定模型/程序/线程
  python ASR\\utils\\transcribe_qwen.py --audio x.wav --ngl 0 --threads 8

参数
----
  --audio PATH      音频文件（wav/flac/mp3 由 llama.cpp 自行解码）
  --mic             从麦克风录一段（与 --audio 二选一）
  --device-id N     麦克风编号（默认按 config/asr.yaml 的 mic_device_name 找）
  --seconds N       录音时长（默认 8）
  --lang LANG       提示语言，如 it / en / zh（写进提示词，帮助模型不串语）
  --model FILE      GGUF 主模型（默认取 Documents\\llamacpp 下那份）
  --mmproj FILE     音频投影器
  --bin FILE        llama-mtmd-cli.exe
  --ngl N           放到显卡的层数（默认 0=纯 CPU；4 GB 卡放不下整模型）
  --threads N       线程数（默认 8）

输出
----
  识别文本 + 一行 JSON（text / lang / audio_sec / infer_sec / rtf / engine）
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[2]
LLAMA = Path(r"<LLAMACPP>")
MODEL_DIR = LLAMA / "ggml-org_Qwen3-ASR-1.7B-GGUF"
SR = 16000


def log(msg: str) -> None:
    print(f"[qwen-asr] {msg}", file=sys.stderr, flush=True)


def default_bin() -> Path:
    cands = sorted(LLAMA.glob("llama-b*-bin-win-cuda-*/llama-mtmd-cli.exe"), reverse=True)
    return cands[0] if cands else LLAMA / "llama-mtmd-cli.exe"


def load_mic_name() -> str:
    try:
        import yaml
        cfg = ROOT / "config" / "asr.yaml"
        if cfg.is_file():
            return str((yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}).get("mic_device_name") or "")
    except Exception:
        pass
    return ""


def resolve_mic(name: str) -> int | None:
    try:
        import sounddevice as sd
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and name and name in d["name"]:
                return i
    except Exception as e:
        log(f"枚举麦克风失败（{type(e).__name__}），用系统默认")
    return None


def record_mic(seconds: float, device_id: int | None, out: Path) -> float:
    import numpy as np
    import sounddevice as sd
    import soundfile as sf

    log(f"录音 {seconds:.1f} 秒（设备 {device_id if device_id is not None else '默认'}）… 现在请说话")
    rec = sd.rec(int(SR * seconds), samplerate=SR, channels=1, dtype="float32", device=device_id)
    sd.wait()
    data = np.asarray(rec).reshape(-1).astype("float32")
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), data, SR)
    log(f"录音结束 → {out.name}（{len(data) / SR:.1f}s）")
    return len(data) / SR


def audio_seconds(path: Path) -> float:
    try:
        import soundfile as sf
        info = sf.info(str(path))
        return info.frames / float(info.samplerate)
    except Exception:
        return 0.0


QFORMAT = re.compile(r"^(?:language\s*(?P<lang>[A-Za-z]+))?\s*<?asr_text>?(?P<text>.*)$", re.S)


def parse_output(raw: str) -> tuple[str, str]:
    """模型输出形如 `language Italian<asr_text>真正的话`，剥成 (语言, 正文)。"""
    s = (raw or "").strip()
    m = QFORMAT.match(s)
    if not m:
        return "", s
    lang = (m.group("lang") or "").strip()
    text = (m.group("text") or "").strip()
    # 兜底：残留的 asr_text 标记再清一次
    text = re.sub(r"^<?asr_text>?", "", text).strip()
    return lang, text


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--audio", default=None)
    ap.add_argument("--mic", action="store_true")
    ap.add_argument("--device-id", type=int, default=None)
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--lang", default="")
    ap.add_argument("--model", default=str(MODEL_DIR / "Qwen3-ASR-1.7B-bf16.gguf"))
    ap.add_argument("--mmproj", default=str(MODEL_DIR / "mmproj-Qwen3-ASR-1.7B-bf16.gguf"))
    ap.add_argument("--bin", default=str(default_bin()))
    ap.add_argument("--ngl", type=int, default=0)
    ap.add_argument("--threads", type=int, default=8)
    args = ap.parse_args()

    for p, label in ((Path(args.bin), "llama-mtmd-cli"), (Path(args.model), "主模型"),
                     (Path(args.mmproj), "音频投影器")):
        if not p.is_file():
            log(f"找不到{label}：{p}")
            return 2

    tmp_dir = Path(tempfile.mkdtemp(prefix="qwenasr-"))
    if args.audio:
        wav = Path(args.audio)
        if not wav.is_file():
            log(f"音频不存在：{wav}")
            return 2
    elif args.mic:
        dev = args.device_id if args.device_id is not None else resolve_mic(load_mic_name())
        wav = tmp_dir / "mic.wav"
        record_mic(args.seconds, dev, wav)
    else:
        log("要么 --audio 给文件，要么 --mic 录音")
        return 2

    prompt = "Transcribe the audio."
    if args.lang:
        prompt = f"Transcribe the audio. It is in {args.lang}."

    cmd = [str(Path(args.bin)), "-m", str(Path(args.model)), "--mmproj", str(Path(args.mmproj)),
           "--audio", str(wav), "-p", prompt, "-ngl", str(args.ngl), "-c", "4096",
           "-t", str(args.threads), "--no-warmup"]
    log(f"调用 llama.cpp 识别（ngl={args.ngl}, threads={args.threads}）…")
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=900)
    except subprocess.TimeoutExpired:
        log("超时（>15 分钟）")
        return 5

    raw = ""
    for line in (r.stdout or "").splitlines():
        if "asr_text" in line or re.match(r"^\s*language\s+\w+", line):
            raw = line.strip()
    if not raw:
        tail = [l for l in (r.stdout or r.stderr or "").splitlines() if l.strip()][-3:]
        log("没拿到识别结果，原始输出尾部：" + " | ".join(tail)[:300])
        return 4

    dur = audio_seconds(wav)
    infer = time.time() - t0
    lang, text = parse_output(raw)
    out = {
        "ok": bool(text),
        "engine": "qwen3-asr-1.7b-gguf",
        "text": text,
        "lang": lang or args.lang or "auto",
        "audio_sec": round(dur, 2),
        "infer_sec": round(infer, 2),
        "rtf": round(infer / dur, 2) if dur else None,
        "ngl": args.ngl,
    }
    print(f"  识别结果：{text or '(空)'}")
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0 if text else 4


if __name__ == "__main__":
    sys.exit(main())
