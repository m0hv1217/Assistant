#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""GPT-SoVITS 合成进程（用 <GPT_SOVITS>\\runtime\\python.exe 运行，不能用 env-ai / snn_env）

为什么单独一个 worker：
    GPT-SoVITS 自带一整套 Python 3.9 + torch 2.0+cu118 运行时，和 Assistant 的
    snn_env / env-ai 都不兼容。跨环境 import 必炸，所以用进程隔离 + 管道通信。
    这个脚本和 TTS/tts_worker.py 遵守**完全相同的协议**，所以 Controller 一行不用改，
    只要在配置里把 python / worker_script 指过来就能换引擎。

协议（stdin / stdout 都是"每行一个 JSON"）：
    启动回报：{"event": "ready", "voice": ..., "load_sec": ..., "engine": "gsv"}
    请求：    {"id": 1, "text": "你好", "out": "D:\\...\\a.wav", "voice": "voice_a_cn"}
    应答：    {"id": 1, "ok": true, "audio_path": ..., "sample_rate": ...,
               "dur": ..., "elapsed": ..., "rtf": ..., "voice": ...}
    只有以 "@@TTS@@ " 开头的行才是协议行，其它输出（GPT-SoVITS 的进度条、警告）
    一律改道 stderr。

音色从 config/tts_voices.json 读，默认 voice_a_cn；清单里 ready=false 的会给中文原因。

用法（由 Controller 自动拉起，手工调试也可以）：
    <GPT_SOVITS>\\runtime\\python.exe TTS\\gsv_worker.py --voice voice_a_cn
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

MARK = "@@TTS@@ "

# 协议通道必须固定 UTF-8：Controller 是用 encoding="utf-8" 开管道的，
# 而 Windows 下 Python 默认跟随控制台代码页（cp936），不锁死就会把中文写坏。
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 真正的协议通道：提前抓住原始 stdout，之后所有普通 print 都改道 stderr
_proto = sys.stdout

DEFAULT_GSV_ROOT = r"<GPT_SOVITS>"


def emit(obj: dict) -> None:
    """只在这个函数里写协议行"""
    _proto.write(MARK + json.dumps(obj, ensure_ascii=False) + "\n")
    _proto.flush()


def log(msg: str) -> None:
    print(f"[gsv-worker] {msg}", file=sys.stderr, flush=True)


# ============================================================
# 音色清单
# ============================================================

def registry_path() -> Path:
    """默认取项目里的 config/tts_voices.json（本文件在 <项目>/TTS/ 下）"""
    return Path(__file__).resolve().parents[1] / "config" / "tts_voices.json"


def load_registry(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def resolve_voice(reg: dict, key: str) -> dict:
    voices = reg.get("voices") or {}
    entry = voices.get(key)
    if entry is None:
        usable = [k for k, v in voices.items() if v.get("ready")]
        raise KeyError(f"音色 {key!r} 不在清单里；可选：{', '.join(usable) or '（空）'}")
    if not entry.get("ready"):
        raise ValueError(f"音色 {key!r} 暂时不可用：{entry.get('note') or '缺零件'}")
    for field, label in (("gpt", "GPT 权重"), ("sovits", "声音模型"), ("ref", "参考音频")):
        p = entry.get(field) or ""
        if not p or not Path(p).is_file():
            raise FileNotFoundError(f"音色 {key!r} 的{label}不存在：{p or '（未配置）'}")
    return entry


def write_infer_yaml(entry: dict, gsv_root: Path) -> Path:
    """按音色写一份 TTS 推理配置。

    注意：GPT-SoVITS 的 TTS_Config 会把这份 yaml **就地改写**（补全默认值、
    按权重重新判定 version），所以只写到临时目录，绝不指向项目里的活配置。

    2026-12-03 关键修复：**这台 <GPU> 上不能开半精度**。实测 32k 的 v2ProPlus 在 fp16
    下整段输出全 0（长度对、声音全无）；48k 的 v5turbo 在 fp16 下也是时好时坏
    （第一句有声音、第二句全 0）。改成一律 fp32 后两者都稳定。
    """
    version = str(entry.get("version") or "v2ProPlus")
    use_half = False        # 一律 fp32：半精度在这张卡上会静音，宁慢勿哑
    tmp_dir = Path(tempfile.gettempdir()) / "assistant-gsv"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = tmp_dir / f"infer_{version}.yaml"
    pretrained = gsv_root / "GPT_SoVITS" / "pretrained_models"
    lines = [
        "custom:",
        f"  bert_base_path: {(pretrained / 'chinese-roberta-wwm-ext-large').as_posix()}",
        f"  cnhuhbert_base_path: {(pretrained / 'chinese-hubert-base').as_posix()}",
        "  device: cuda",
        f"  is_half: {'true' if use_half else 'false'}",
        f"  t2s_weights_path: {Path(entry['gpt']).as_posix()}",
        f"  version: {version}",
        f"  vits_weights_path: {Path(entry['sovits']).as_posix()}",
        "",
    ]
    yaml_path.write_text("\n".join(lines), encoding="utf-8")
    log(f"推理配置：version={version} is_half={use_half}（一律 fp32，防静音）")
    return yaml_path


# ============================================================
# 主流程
# ============================================================

def build_req(text: str, entry: dict, seed: int = -1) -> dict:
    """组装 GPT-SoVITS 的推理请求（最快档：流式 + 固定长度块）"""
    prompt_text = entry.get("prompt_text") or ""
    return {
        "text": text,
        "text_lang": "zh",
        "ref_audio_path": entry["ref"],
        "prompt_text": prompt_text,
        "prompt_lang": entry.get("prompt_lang") or "zh",
        "top_k": 15,
        "top_p": 1.0,
        "temperature": 1.0,
        "text_split_method": "cut5",
        "batch_size": 1,
        "batch_threshold": 0.75,
        "split_bucket": True,
        "speed_factor": 1.0,
        "fragment_interval": 0.3,
        "seed": seed,
        "media_type": "wav",
        "parallel_infer": True,
        "repetition_penalty": 1.35,
        "sample_steps": None,
        "cfg_rate": None,
        "super_sampling": False,
        "overlap_length": 2,
        "min_chunk_length": 16,
        "streaming_mode": True,
        "return_fragment": False,
        "fixed_length_chunk": True,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="voice_a_cn", help="音色 key（见 config/tts_voices.json）")
    ap.add_argument("--registry", default="", help="清单路径，留空用项目里的")
    ap.add_argument("--gsv-root", default="", help="GPT-SoVITS 根目录，留空用默认")
    ap.add_argument("--tts-root", default="", help="Controller 会传，这里是兼容占位")
    ap.add_argument("--no-warmup", action="store_true", help="跳过启动预热（调试用）")
    args = ap.parse_args()

    reg_path = Path(args.registry) if args.registry else registry_path()
    try:
        reg = load_registry(reg_path)
    except Exception as e:
        emit({"id": 0, "ok": False, "error": f"读不到音色清单 {reg_path}: {type(e).__name__}: {e}"})
        return 2

    voice_key = args.voice or reg.get("default_voice") or "voice_a_cn"

    gsv_root = Path(args.gsv_root or DEFAULT_GSV_ROOT)
    if not (gsv_root / "GPT_SoVITS").is_dir():
        emit({"id": 0, "ok": False, "error": f"找不到 GPT-SoVITS 目录: {gsv_root}"})
        return 2

    try:
        entry = resolve_voice(reg, voice_key)
    except Exception as e:
        emit({"id": 0, "ok": False, "error": str(e)})
        return 2

    log(f"音色 {voice_key}｜{entry.get('label')}｜版本 {entry.get('version')}")
    log(f"参考音频 {Path(entry['ref']).name}")
    log(f"配文 {(entry.get('prompt_text') or '（留空）')[:40]}")

    os.chdir(str(gsv_root))
    sys.path.insert(0, str(gsv_root))

    import numpy as np
    import soundfile as sf
    import torch

    t0 = time.time()
    try:
        with contextlib.redirect_stdout(sys.stderr):
            from GPT_SoVITS.TTS_infer_pack.TTS import TTS, TTS_Config
            yaml_path = write_infer_yaml(entry, gsv_root)
            cfg = TTS_Config(str(yaml_path))
            pipe = TTS(cfg)
        log(f"模型加载完成（{time.time() - t0:.1f}s）version={cfg.version} device={cfg.device}")
    except Exception as e:
        emit({"id": 0, "ok": False, "error": f"加载失败: {type(e).__name__}: {e}"})
        return 3

    # 预热：第一次合成要捕获 CUDA 图 + 编码参考音频，慢 3~5 倍。
    # 不预热的话第一句真话就要等十几秒。
    if not args.no_warmup:
        tw = time.time()
        try:
            with contextlib.redirect_stdout(sys.stderr):
                for _ in pipe.run(build_req("嗯。", entry, seed=42)):
                    pass
            log(f"预热完成（{time.time() - tw:.1f}s）")
        except Exception as e:
            log(f"预热失败（不影响使用）: {type(e).__name__}: {e}")

    load_sec = round(time.time() - t0, 2)
    emit({"event": "ready", "engine": "gsv", "voice": voice_key,
          "label": entry.get("label"), "load_sec": load_sec})
    log(f"就绪，总加载 {load_sec}s")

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
            want = str(req.get("voice") or voice_key)

            if not text:
                emit({"id": req_id, "ok": False, "error": "text 为空"})
                continue

            # 允许运行时换音色（清单里的别的就绪音色）
            if want != voice_key:
                try:
                    entry2 = resolve_voice(reg, want)
                except Exception as e:
                    emit({"id": req_id, "ok": False, "error": str(e)})
                    continue
                with contextlib.redirect_stdout(sys.stderr):
                    yaml_path = write_infer_yaml(entry2, gsv_root)
                    cfg = TTS_Config(str(yaml_path))
                    pipe = TTS(cfg)
                entry = entry2
                voice_key = want
                log(f"已切换音色 → {voice_key}")

            if not out:
                out = str(Path(tempfile.gettempdir()) / "assistant-gsv" /
                          f"gsv_{int(time.time() * 1000)}.wav")

            t1 = time.time()
            parts = []
            sr = 0
            with contextlib.redirect_stdout(sys.stderr):
                for sr_i, audio in pipe.run(build_req(text, entry)):
                    sr = int(sr_i)
                    parts.append(np.asarray(audio))
            elapsed = time.time() - t1

            if not parts:
                emit({"id": req_id, "ok": False, "error": "合成没有返回音频"})
                continue

            wav = np.concatenate(parts) if len(parts) > 1 else parts[0]
            # 2026-12-03 修：32k 音色的输出曾经全是静音 —— 拿到的是 float[-1,1]，
            # 直接 sf.write 会被当成 PCM 整型写坏。这里统一转成 int16 再落盘。
            src_dtype = wav.dtype
            peak = float(np.max(np.abs(wav))) if wav.size else 0.0
            if wav.dtype != np.int16:
                if peak <= 1.5:                       # float [-1,1]
                    wav = np.clip(wav, -1.0, 1.0) * 32767.0
                wav = wav.astype(np.int16)
            log(f"音频 dtype {src_dtype} 峰值 {peak:.4f} → 写 int16，"
                f"输出峰值 {int(np.max(np.abs(wav))) if wav.size else 0}")
            out_peak = int(np.max(np.abs(wav))) if wav.size else 0
            if out_peak == 0:
                # 2026-12-03：曾经整段静音还报 ok，害得播报"没声音但看不出来"。
                # 现在一律当失败上报，绝不再静默放过。
                emit({"id": req_id, "ok": False,
                      "error": "合成结果是静音（全 0）——多半是半精度问题，"
                               "已对 32k 音色强制 fp32，若仍出现请把日志发给开发者"})
                continue
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            sf.write(out, wav, sr, subtype="PCM_16")

            dur = len(wav) / float(sr) if sr else 0.0
            rtf = elapsed / dur if dur > 0 else 0.0
            log(f"合成 {dur:.2f}s 音频用了 {elapsed:.2f}s（RTF={rtf:.2f}）")
            emit({
                "id": req_id,
                "ok": True,
                "audio_path": out,
                "sample_rate": sr,
                "dur": round(dur, 2),
                "elapsed": round(elapsed, 2),
                "rtf": round(rtf, 2),
                "voice": voice_key,
            })
        except Exception as e:
            log(f"合成异常: {type(e).__name__}: {e}")
            emit({"id": req_id, "ok": False, "error": f"{type(e).__name__}: {e}"})

    log("stdin 关闭，退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
