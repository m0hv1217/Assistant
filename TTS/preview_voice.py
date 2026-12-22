#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""音色试听（用 env-ai 的 python 运行，和正式播报走同一条合成路径）。

为什么单独一个脚本：
    正式播报是 Controller 拉起 TTS/tts_worker.py，跨环境 import 会炸（env-ai 的 scipy/torch
    与 snn_env 不同）。试听也走 worker，保证"听到的"就是"平时播报的音色"。

用法：
    <env-ai>\\Scripts\\python.exe TTS\\preview_voice.py --voice Yuewen [--text "…"] [--no-cache]

输出：最后一行是一个 JSON（供启动器解析）：
    {"ok": true, "voice": "Yuewen", "audio": "...wav", "dur": 6.2,
     "synth_sec": 10.4, "device": "扬声器 (Realtek(R) Audio)", "cached": false}
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

# 输出（含声卡中文名）一律走 UTF-8，否则父进程按 UTF-8 解码会变乱码
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEXT = "先帝创业未半而中道崩殂，今天下三分，益州疲弊，此诚危急存亡之秋也。"
MARK = "@@TTS@@ "

# 与 Controller/output/tts_client.py 保持一致的"虚拟声卡"黑名单：
# 这些设备声音进去就没了（实测 Windows 默认设备常是 Steam Streaming Speakers）
_VIRTUAL_HINTS = ("steam", "virtual", "nvidia", "vb-audio", "voicemeeter",
                  "obs", "sound mapper", "主声音驱动程序", "microsoft sound mapper")


def log(msg: str) -> None:
    print(f"[preview] {msg}", file=sys.stderr, flush=True)


def cache_path(voice: str) -> Path:
    safe = "".join(ch for ch in voice if ch.isalnum() or ch in "-_") or "voice"
    d = ROOT / "data" / "tts_data" / "preview"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{safe}.wav"


def synth(voice: str, text: str, out: Path, timeout: float = 180.0) -> dict:
    """用正式 worker 合成一句（stdin/stdout 逐行 JSON）。"""
    python = sys.executable
    worker = ROOT / "TTS" / "tts_worker.py"
    cmd = [python, str(worker), "--voice", voice]
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", env=env, cwd=str(ROOT))
    req = json.dumps({"id": 1, "text": text, "out": str(out), "voice": voice},
                     ensure_ascii=False)
    try:
        proc.stdin.write(req + "\n")
        proc.stdin.flush()
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line.startswith(MARK.strip()):
                continue
            obj = json.loads(line[len(MARK.strip()):].strip())
            if obj.get("event") == "ready":
                log(f"worker 就绪（加载 {obj.get('load_sec')}s）")
                continue
            if int(obj.get("id") or 0) == 1:
                obj["_total"] = round(time.time() - t0, 1)
                return obj
        return {"ok": False, "error": "合成超时（没等到结果）"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def resolve_device(sd, want: str = ""):
    """挑一个真实声卡（跳过 Steam/虚拟设备），返回 (index, name)。"""
    devs = sd.query_devices()
    want = (want or "").strip()
    if want:
        low = want.lower()
        for i, d in enumerate(devs):
            if d["max_output_channels"] > 0 and low in d["name"].lower():
                return i, d["name"]
    try:
        default = sd.default.device[1]
    except Exception:
        default = -1

    def real(name: str) -> bool:
        low = name.lower()
        return not any(h in low for h in _VIRTUAL_HINTS)

    if 0 <= default < len(devs) and devs[default]["max_output_channels"] > 0 \
            and real(devs[default]["name"]):
        return default, devs[default]["name"]
    for i, d in enumerate(devs):
        if d["max_output_channels"] >= 2 and real(d["name"]):
            return i, d["name"]
    return None, "(没找到真实声卡，用系统默认)"


def play(wav: Path, want: str = "") -> tuple[bool, str]:
    try:
        import sounddevice as sd
        import soundfile as sf
        data, sr = sf.read(str(wav), dtype="float32", always_2d=False)
        dev, name = resolve_device(sd, want)
        sd.play(data, sr, device=dev)
        sd.wait()                    # 试听要等播完，否则进程退出会掐断
        return True, name
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="Yuewen")
    ap.add_argument("--text", default=DEFAULT_TEXT)
    ap.add_argument("--device", default="", help="指定声卡名（留空=自动挑真实声卡）")
    ap.add_argument("--no-cache", action="store_true", help="忽略缓存，重新合成")
    ap.add_argument("--no-play", action="store_true", help="只合成不播放（调试用）")
    args = ap.parse_args()

    out = cache_path(args.voice)
    cached = out.is_file() and out.stat().st_size > 1000 and not args.no_cache
    res = {"ok": True, "voice": args.voice, "audio": str(out), "cached": cached}

    if cached:
        res["synth_sec"] = 0.0
        try:                      # 缓存也要报时长，界面上才显示"X 秒音频"
            import soundfile as sf
            info = sf.info(str(out))
            res["dur"] = round(info.frames / float(info.samplerate), 2)
        except Exception:
            res["dur"] = None
        log(f"用缓存：{out.name}")
    else:
        log(f"开始合成（voice={args.voice}）…")
        r = synth(args.voice, args.text, out)
        if not r.get("ok"):
            res.update(ok=False, error=r.get("error") or "合成失败")
            print(json.dumps(res, ensure_ascii=False), flush=True)
            return 3
        res.update(dur=r.get("dur"), synth_sec=r.get("elapsed"),
                   cache_written=True)

    if not args.no_play:
        ok, dev_name = play(out, args.device)
        res["ok"] = bool(res.get("ok")) and ok
        res["device"] = dev_name
        if not ok:
            res["error"] = f"播放失败：{dev_name}"

    print(json.dumps(res, ensure_ascii=False), flush=True)
    return 0 if res.get("ok") else 4


if __name__ == "__main__":
    sys.exit(main())
