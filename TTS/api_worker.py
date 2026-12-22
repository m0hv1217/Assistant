#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DeepSeek 官方 TTS 的合成进程（用 snn_env 的 python 跑，纯 HTTP，不占显存/CPU）

接口（官方文档 2026-12）：
    POST https://api.deepseek.com/v1/tools/tts
    Authorization: Bearer <同一个 DeepSeek API Key>
    {"text": ..., "voice_id": "stella"|"tide", "format": "wav", "filter_markdown": true}
    返回 audio/wav 流；音色只有两个：stella（海星·女声·默认）、tide（暗潮·男声）；
    语种按文本自动识别（普通话/粤语/英/日/韩/马来/阿拉伯/印尼/泰/越南），不支持调速。

**这个接口返回的是"流式 WAV"**：RIFF 与 data 块的长度字段都是 0xFFFFFFFF（未知），
所以拿到的字节必须先修好 WAV 头，否则所有读 WAV 的库都会把时长算成几万秒。

协议和 TTS/tts_worker.py、TTS/gsv_worker.py 完全一致，所以 Controller 一行不用改：
    启动：{"event": "ready", "engine": "api", "voice": ..., "key": true/false}
    请求：{"id": 1, "text": "你好", "out": "...a.wav", "voice": "stella"}
    应答：{"id": 1, "ok": true, "audio_path": ..., "sample_rate": 24000,
           "dur": ..., "elapsed": ..., "rtf": ..., "voice": ...}
    只有 "@@TTS@@ " 开头的行是协议行，其它输出走 stderr。

手工调试：
    <snn_env python> TTS/api_worker.py --voice stella
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MARK = "@@TTS@@ "
for _s in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
_proto = sys.stdout

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "launcher.json"
DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_VOICE = "stella"
MAX_CHUNK = 600          # 单请求 chars 上限（官方 10000，这里留足余量）
MAX_BODY = 60 * 1024     # 官方请求体上限 64 KiB


def emit(obj: dict) -> None:
    _proto.write(MARK + json.dumps(obj, ensure_ascii=False) + "\n")
    _proto.flush()


def log(msg: str) -> None:
    print(f"[api-tts] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 配置
def read_llm_cfg() -> dict:
    try:
        d = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"读不到 {CONFIG.name}：{type(e).__name__}: {e}")
        return {}
    return d.get("llm") or {}


def endpoint(llm: dict) -> str:
    base = str(llm.get("api_base") or "").strip().rstrip("/")
    if not base or "deepseek" not in base.lower():
        base = DEFAULT_BASE
    if base.endswith("/v1"):
        return base + "/tools/tts"
    return base + "/v1/tools/tts"


# ---------------------------------------------------------------- WAV
def fix_wav_header(raw: bytes) -> tuple[bytes, int, int]:
    """把 0xFFFFFFFF 的长度字段改成真实值；返回 (修好的字节, 采样率, 声道)。"""
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise ValueError("返回的不是 WAV 音频")
    out = bytearray(raw)
    struct.pack_into("<I", out, 4, len(out) - 8)
    i, sr, ch = 12, 24000, 1
    while i + 8 <= len(out):
        cid = bytes(out[i:i + 4])
        size = struct.unpack_from("<I", out, i + 4)[0]
        if cid == b"fmt ":
            ch = struct.unpack_from("<H", out, i + 10)[0] or 1
            sr = struct.unpack_from("<I", out, i + 12)[0] or 24000
        elif cid == b"data":
            real = len(out) - (i + 8)
            struct.pack_into("<I", out, i + 4, real)
            return bytes(out), sr, ch
        if size in (0, 0xFFFFFFFF):
            break
        i += 8 + size + (size & 1)
    raise ValueError("WAV 里没找到 data 块")


def pcm_of(raw: bytes) -> tuple[bytes, int, int]:
    """修头 + 取出纯 PCM（多段拼接用）。"""
    fixed, sr, ch = fix_wav_header(raw)
    i = fixed.find(b"data")
    return fixed[i + 8:], sr, ch


def peak_rms(pcm: bytes) -> tuple[float, float]:
    import numpy as np

    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
    if not a.size:
        return 0.0, 0.0
    return float(np.max(np.abs(a))), float(np.sqrt(np.mean(a ** 2)))


# ---------------------------------------------------------------- 合成
def split_text(text: str) -> list[str]:
    """按句末标点切成不超过 MAX_CHUNK 的段（避免一次塞太多被 400/体积上限挡）。"""
    text = (text or "").strip()
    if len(text) <= MAX_CHUNK:
        return [text] if text else []
    cuts = "。！？；\n.?!;"
    parts, buf = [], ""
    for ch in text:
        buf += ch
        if len(buf) >= MAX_CHUNK and ch in cuts:
            parts.append(buf)
            buf = ""
        elif len(buf) >= MAX_CHUNK * 2:      # 一整段没有标点，硬切
            parts.append(buf)
            buf = ""
    if buf.strip():
        parts.append(buf)
    return parts


def synth_chunk(key: str, url: str, text: str, voice: str, timeout: float = 120.0) -> bytes:
    body = json.dumps({"text": text, "voice_id": voice, "format": "wav",
                       "filter_markdown": True}, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_BODY:
        raise ValueError("这段文字太长（单次请求体超过 64 KB）")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    if not raw:
        raise ValueError("服务端返回了空音频")
    return raw


def friendly(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        code = e.code
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            detail = ""
        table = {400: "文本没通过内容审核或为空", 401: "API Key 无效",
                 403: "这个 Key 没有 TTS 权限", 429: "账号并发超限，稍后再试",
                 503: "DeepSeek 服务繁忙，稍后再试", 504: "合成超时，稍后再试"}
        return f"{code} {table.get(code, '接口报错')} {detail}".strip()
    if isinstance(e, urllib.error.URLError):
        return f"连不上 DeepSeek（{e.reason}）"
    return f"{type(e).__name__}: {e}"


def synthesize(key: str, url: str, text: str, voice: str, out: Path) -> dict:
    t0 = time.time()
    parts = split_text(text)
    if not parts:
        raise ValueError("要念的文字是空的")
    pcms, sr, ch = [], 24000, 1
    for idx, chunk in enumerate(parts):
        last_err = None
        for attempt in (1, 2):                # 断流/5xx 重试一次
            try:
                raw = synth_chunk(key, url, chunk, voice)
                pcm, sr, ch = pcm_of(raw)
                if not pcm:
                    raise ValueError("音频内容为空")
                pcms.append(pcm)
                last_err = None
                break
            except Exception as e:
                last_err = e
                log(f"第 {idx + 1}/{len(parts)} 段第 {attempt} 次失败：{friendly(e)}")
                time.sleep(0.6)
        if last_err is not None:
            raise last_err
    pcm_all = b"".join(pcms)
    peak, rms = peak_rms(pcm_all)
    if peak < 0.01 or rms < 0.001:
        raise ValueError(f"返回的音频几乎是静音（峰值 {peak:.3f}），当成失败")
    out.parent.mkdir(parents=True, exist_ok=True)
    n = len(pcm_all) // 2
    with open(out, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", 36 + len(pcm_all)) + b"WAVE")
        f.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, ch, sr, sr * ch * 2, ch * 2, 16))
        f.write(b"data" + struct.pack("<I", len(pcm_all)))
        f.write(pcm_all)
    dur = n / sr
    elapsed = time.time() - t0
    return {"audio_path": str(out), "sample_rate": sr, "dur": round(dur, 2),
            "elapsed": round(elapsed, 2), "rtf": round(elapsed / dur, 2) if dur else 0,
            "bytes": len(pcm_all), "peak": round(peak, 3), "chunks": len(parts)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--tts-root", default=str(ROOT))
    args, _ = ap.parse_known_args()

    t0 = time.time()
    llm = read_llm_cfg()
    key = str(llm.get("api_key") or "").strip()
    url = endpoint(llm)
    voice = (args.voice or DEFAULT_VOICE).strip()
    if voice not in ("stella", "tide"):
        log(f"音色 {voice} 不是 DeepSeek 的（只有 stella/tide），改用 {DEFAULT_VOICE}")
        voice = DEFAULT_VOICE
    emit({"event": "ready", "engine": "api", "voice": voice, "key": bool(key),
          "url": url, "load_sec": round(time.time() - t0, 2)})
    log(f"就绪：voice={voice} url={url} key={'有' if key else '无'}")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            log(f"看不懂的请求：{line[:120]}")
            continue
        rid = req.get("id")
        text = str(req.get("text") or "")
        out = Path(str(req.get("out") or ""))
        if req.get("voice") and req["voice"] in ("stella", "tide"):
            voice = req["voice"]
        t1 = time.time()
        try:
            if not key:
                raise ValueError("还没配 DeepSeek 的 API Key（启动器 → 模型来源 → 外部 API 里填）")
            if not str(out):
                raise ValueError("请求里没给 out 路径")
            r = synthesize(key, url, text, voice, out)
            emit({"id": rid, "ok": True, "voice": voice, **r})
            log(f"id={rid} {r['dur']}s / 用时 {r['elapsed']}s / RTF {r['rtf']} / "
                f"峰值 {r['peak']}")
        except Exception as e:
            msg = friendly(e) if not isinstance(e, ValueError) else str(e)
            emit({"id": rid, "ok": False, "voice": voice, "error": msg,
                  "elapsed": round(time.time() - t1, 2)})
            log(f"id={rid} 失败：{msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
