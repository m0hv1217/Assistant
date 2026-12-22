#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""常驻 TTS 合成进程（必须用 env-ai 的 python 运行，不能用 snn_env）

为什么单独一个进程：
    TTS 项目在 env-ai 环境（torch 2.8 / scipy 1.14），Assistant 在 snn_env
    （scipy 必须 <1.14）。跨环境 import 必炸，所以用进程隔离 + 管道通信。

协议（stdin / stdout 都是"每行一个 JSON"）：
    请求：{"id": 1, "text": "你好", "out": "D:\\...\\data\\tts\\a.wav", "voice": "Xiaoyu"}
    应答：只有以 "@@TTS@@ " 开头的行才是协议行，其它输出（torch 警告等）一律走 stderr。

    启动时会先发一行 {"event": "ready", "voice": ..., "load_sec": ...}。

用法（由 Controller 自动拉起，手工调试也可以）：
    <env-ai>\\Scripts\\python.exe TTS\\tts_worker.py --voice Xiaoyu
"""
from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from pathlib import Path

# 兜底：本进程可能被没设 PYTHONIOENCODING/PYTHONUTF8 的父进程以管道拉起，
# Windows 中文系统下 stdio 会退回 GBK（cp936）→ 中文 JSON 请求乱码 →
# MOSS 报 pybind cast 错（Unable to cast ... '?'）。必须在抓 _proto 之前改 UTF-8。
try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MARK = "@@TTS@@ "

# 真正的协议通道：提前抓住原始 stdout，之后所有普通 print 都改道 stderr
_proto = sys.stdout


def emit(obj: dict) -> None:
    """只在这个函数里写协议行"""
    _proto.write(MARK + json.dumps(obj, ensure_ascii=False) + "\n")
    _proto.flush()


def log(msg: str) -> None:
    """诊断日志走 stderr，绝不污染协议"""
    print(f"[tts-worker] {msg}", file=sys.stderr, flush=True)


def _find_model_dir(root: Path, prefix: str) -> Path | None:
    """兼容两种布局：目录本身就是模型 / 或者下面还有 snapshots/<hash>"""
    direct = root / prefix
    if (direct / "config.json").exists():
        return direct
    snaps = sorted((direct / "snapshots").glob("*/config.json")) if (direct / "snapshots").is_dir() else []
    if snaps:
        return snaps[-1].parent
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tts-root", default=r"<ENV_AI>\project\TTS")
    ap.add_argument("--voice", default="Xiaoyu")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--preload", action="store_true", default=True)
    args = ap.parse_args()

    tts_root = Path(args.tts_root)
    moss_src = tts_root / "MOSS-TTS-Nano"
    ckpt = _find_model_dir(tts_root, "moss_nano_100m")
    tok = _find_model_dir(tts_root, "moss_audio_tok_nano")
    if not moss_src.is_dir():
        emit({"id": 0, "ok": False, "error": f"找不到 MOSS 源码目录: {moss_src}"})
        return 2
    if ckpt is None or tok is None:
        emit({"id": 0, "ok": False, "error": "找不到模型目录（moss_nano_100m / moss_audio_tok_nano）"})
        return 2

    sys.path.insert(0, str(moss_src))

    # 线程数：默认 6 线程；这里显式设一次并记进日志，便于排查"为什么这么慢"
    try:
        import os
        import torch
        n_threads = max(1, min(8, (os.cpu_count() or 4)))
        torch.set_num_threads(n_threads)
        torch.set_num_interop_threads(1)
        log(f"torch 线程数 = {n_threads}")
    except Exception as e:
        log(f"设置 torch 线程失败（忽略）: {e}")

    t0 = time.time()
    try:
        # 模型加载期间的一切 print 都赶去 stderr
        with contextlib.redirect_stdout(sys.stderr):
            from moss_tts_nano_runtime import NanoTTSService
            service = NanoTTSService(
                checkpoint_path=str(ckpt),
                audio_tokenizer_path=str(tok),
                device=args.device,
                dtype="float32" if args.device == "cpu" else "auto",
                attn_implementation="sdpa",
                output_dir=str(tts_root / "test_outputs" / "controller"),
            )
            if args.preload:
                service.preload(voices=[args.voice], load_model=True)
    except Exception as e:
        emit({"id": 0, "ok": False, "error": f"初始化失败: {type(e).__name__}: {e}"})
        return 3

    emit({"event": "ready", "voice": args.voice, "load_sec": round(time.time() - t0, 2)})
    log(f"就绪，voice={args.voice}，加载 {time.time() - t0:.1f}s")

    import numpy as np

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = 0
        try:
            req = json.loads(line)
            req_id = int(req.get("id", 0))
            text = str(req.get("text", "")).strip()
            out = str(req.get("out", "")).strip()
            voice = str(req.get("voice") or args.voice)
            if not text:
                emit({"id": req_id, "ok": False, "error": "text 为空"})
                continue
            if not out:
                out = str(tts_root / "test_outputs" / "controller" / f"tts_{int(time.time() * 1000)}.wav")

            t1 = time.time()
            with contextlib.redirect_stdout(sys.stderr):
                res = service.synthesize(
                    text=text,
                    voice=voice,
                    mode="voice_clone",
                    output_audio_path=out,
                    max_new_frames=375,
                )
            # 注意：NanoTTSService 不会真的写文件，必须自己存
            import soundfile as sf
            wav = np.asarray(res["waveform_numpy"])
            sr = int(res["sample_rate"])
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            sf.write(out, wav, sr)

            dur = (len(wav) / sr) if sr > 0 else 0.0
            elapsed = time.time() - t1
            rtf = (elapsed / dur) if dur > 0 else 0.0
            log(f"合成 {dur:.2f}s 音频用了 {elapsed:.2f}s（RTF={rtf:.2f}）")
            emit({
                "id": req_id,
                "ok": True,
                "audio_path": out,
                "sample_rate": sr,
                "dur": round(dur, 2),
                "elapsed": round(elapsed, 2),
                "rtf": round(rtf, 2),
                "voice": voice,
            })
        except Exception as e:
            emit({"id": req_id, "ok": False, "error": f"{type(e).__name__}: {e}"})

    log("stdin 关闭，退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
