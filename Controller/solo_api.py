#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""单项调用（solo）—— 把四个能力各自单独开成一个 HTTP 接口。

挂在 Controller 的 :8095 上：

    GET  /api/solo/caps     四个能力现在能不能用、用的哪个模型/音色
    POST /api/solo/llm      只问模型（不注入人设/历史/背景，不播报）
    POST /api/solo/asr      只做识别（whisper / qwen 两种离线引擎；mic / 文件 / base64）
    POST /api/solo/tts      只做合成（默认只出 wav 不发声；play=true 才播）
    POST /api/solo/cv       只做视觉（上传图片 / camera=true 直接抓一帧）

设计原则：
    1. **不碰正式链路**：不写对话历史、不进播报队列、不改 WorldState；
    2. 重活全在子进程或线程池里，出错只回一句中文说明，不影响主控本身；
    3. Controller 只绑 127.0.0.1，所以这些口子只有本机能调。

参数细节见各函数 docstring；不想记的话先 `GET /api/solo/caps` 看一遍。
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

import requests
from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool

ROOT = Path(__file__).resolve().parents[1]
ASR_UTILS = ROOT / "ASR" / "utils"
WHISPER_DIR = ROOT / "ASR" / "models" / "sherpa-onnx-whisper-small"
QWEN_DIR = Path(r"<LLAMACPP>\ggml-org_Qwen3-ASR-1.7B-GGUF")
LAUNCHER_JSON = ROOT / "config" / "launcher.json"
SOLO_TMP = ROOT / "data" / "asr_data" / "cache" / "solo"


def _offline_engine() -> str:
    """启动页「离线识别」选的那个；没设过就自动挑（Qwen 在就用 Qwen）。

    对应 config/launcher.json 的 asr.offline_engine：
      auto（默认）/ qwen / whisper / none
    none 表示"不用离线识别"，但接口总得有个引擎，就退回最快的 Whisper。
    """
    want = ""
    try:
        data = json.loads(LAUNCHER_JSON.read_text(encoding="utf-8"))
        want = str((data.get("asr") or {}).get("offline_engine") or "").strip().lower()
    except (OSError, ValueError) as e:
        print(f"[solo] 读不到启动器配置，离线识别按默认挑：{e}")
    if want in ("qwen", "whisper"):
        return want
    if want == "none":
        return "whisper"
    qwen_ok = QWEN_DIR.is_dir() and any(QWEN_DIR.glob("Qwen3-ASR*.gguf"))
    return "qwen" if qwen_ok else "whisper"


# TTS 相关（缺库时整体降级，不影响别的接口）
try:
    from .output.tts_client import (TTSClient, TTSConfig, split_sentences,
                                    _cap_sentence_len)
    TTS_OK = True
    _TTS_DEFAULTS = TTSConfig()
except Exception as _e:                                    # pragma: no cover
    TTSClient = None                                       # type: ignore
    TTSConfig = None                                       # type: ignore
    split_sentences = None                                 # type: ignore
    _cap_sentence_len = None                               # type: ignore
    TTS_OK = False
    _TTS_DEFAULTS = None
    _TTS_IMPORT_ERR = f"{type(_e).__name__}: {_e}"

DEFAULT_SOLO_SYSTEM = "你是家里的助手。直接回答问题，不要客套，不要自我介绍。"

# voice → TTSClient（音色与当前播报音色不同时，各自常驻一个 worker）
_EXTRA_TTS: dict = {}
_TTS_LOCK = threading.Lock()


def _ts() -> str:
    t = time.localtime()
    return f"[{t.tm_hour:02d}:{t.tm_min:02d}:{t.tm_sec:02d}]"


def _last_json_line(text: str) -> Optional[dict]:
    """从脚本输出里取最后一行 JSON（transcribe*.py 的约定）。"""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if len(line) > 2 and line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except Exception:
                continue
    return None


async def _read_body(request: Request) -> tuple[dict, Optional[bytes]]:
    """同时吃 JSON 和 multipart 表单，返回 (参数字典, 上传的原始字节)。

    multipart 里任选一个字段名：file / audio / image。
    """
    ct = (request.headers.get("content-type") or "").lower()
    if ct.startswith("multipart/form-data") or ct.startswith(
            "application/x-www-form-urlencoded"):
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str)}
        data = None
        for key in ("file", "audio", "image"):
            item = form.get(key)
            if item is not None and hasattr(item, "read"):
                data = await item.read()
                break
        return payload, data

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return payload, None


def _b64_bytes(s: str) -> Optional[bytes]:
    if not s:
        return None
    try:
        return base64.b64decode(s.split(",")[-1])
    except Exception:
        return None


def _as_seconds(v, default: float = 8.0) -> float:
    """mic 参数兼容 true / 8 / "8"。"""
    try:
        n = float(v)
        if 0.5 <= n <= 120:
            return n
    except (TypeError, ValueError):
        pass
    return default


def _run_script(cmd: list, timeout: float) -> tuple:
    """跑一个子进程，返回 (CompletedProcess, 用了几秒)。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    t0 = time.time()
    p = subprocess.run(
        cmd, cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
    )
    return p, time.time() - t0


# ============================================================
# 注册
# ============================================================

def register(app: FastAPI, *, cv_base: str, asr_base: str, get_ctrl) -> None:
    """把 /api/solo/* 挂到 Controller 的 app 上。

    get_ctrl: 返回 Controller 实例的函数（用来拿 llm_client / tts）
    """

    def _ctrl():
        try:
            return get_ctrl() if callable(get_ctrl) else None
        except Exception:
            return None

    def _err(msg: str, **extra) -> dict:
        d = {"ok": False, "error": msg}
        d.update(extra)
        return d

    # --------------------------------------------------------
    # 能力总览
    # --------------------------------------------------------

    @app.get("/api/solo/caps")
    def solo_caps():
        ctrl = _ctrl()
        out: dict = {"ok": True, "controller": ctrl is not None}

        # --- LLM ---
        llm = getattr(ctrl, "llm_client", None)
        if llm is None:
            out["llm"] = {"ok": False,
                          "hint": "Controller 没有 LLM 客户端（是不是用 --no-llm 起的？）"}
        else:
            cfg = getattr(llm, "cfg", None)
            caps = getattr(ctrl, "llm_caps", {}) or {}
            try:
                backend = llm.backend_label()
            except Exception:
                backend = ""
            try:
                reachable = bool(llm.is_reachable(1.0))
            except Exception:
                reachable = False
            out["llm"] = {
                "ok": True,
                "backend": backend,
                "model": getattr(cfg, "model", "") or "(服务端默认)",
                "vision": bool(caps.get("vision")),
                "reachable": reachable,
                "hint": "" if reachable else "现在连不上模型，先确认端点/密钥",
            }

        # --- ASR ---
        whisper_files = ["small-encoder.int8.onnx", "small-decoder.int8.onnx",
                         "small-tokens.txt"]
        whisper_ok = all((WHISPER_DIR / f).is_file() for f in whisper_files)
        qwen_ok = QWEN_DIR.is_dir() and any(QWEN_DIR.glob("Qwen3-ASR*.gguf"))
        svc = {"ok": False}
        try:
            r = requests.get(f"{asr_base}/status", timeout=1.5)
            st = r.json() if r.status_code == 200 else {}
            svc = {"ok": bool(st), "running": bool(st.get("running")),
                   "model": st.get("model"), "language": st.get("language")}
        except Exception:
            svc = {"ok": False, "hint": "ASR 服务没起来（离线引擎不受影响）"}
        out["asr"] = {
            "ok": whisper_ok or qwen_ok,
            "engines": {
                "whisper": {"ok": whisper_ok,
                            "model": "sherpa-onnx-whisper-small（int8，多语种含意大利语）",
                            "speed": "快，RTF≈0.5"},
                "qwen": {"ok": qwen_ok,
                         "model": "Qwen3-ASR-1.7B（GGUF，CPU）",
                         "speed": "准，RTF≈1.9"},
            },
            "service": svc,
            "offline_engine": _offline_engine(),
        }

        # --- TTS ---
        base = getattr(ctrl, "tts", None)
        resident = bool(base is not None and getattr(base, "available", False))
        voice = "Yuewen"
        py = ""
        if TTS_OK and _TTS_DEFAULTS is not None:
            py = getattr(_TTS_DEFAULTS, "python", "")
        if resident:
            voice = getattr(getattr(base, "cfg", None), "voice", voice) or voice
        out["tts"] = {
            "ok": bool(TTS_OK),
            "resident": resident,
            "voice": voice,
            "python": py,
            "hint": ("" if TTS_OK else
                     f"TTS 客户端导入失败（{globals().get('_TTS_IMPORT_ERR', '')}）"),
            "note": "换成别的音色会另起一个后台进程（约 540 MB 内存，首次加载较慢）",
        }

        # --- CV ---
        try:
            r = requests.get(f"{cv_base}/health", timeout=1.5)
            ok = r.status_code == 200
            detail = r.json() if ok else {}
            out["cv"] = {"ok": ok, "base": cv_base,
                         "detail": detail if isinstance(detail, dict) else {}}
        except Exception:
            out["cv"] = {"ok": False, "base": cv_base,
                         "hint": "CV 没启动；启动后这个口子会自动可用"}

        return out

    # --------------------------------------------------------
    # LLM：只问模型
    # --------------------------------------------------------

    @app.post("/api/solo/llm")
    async def solo_llm(request: Request):
        """{text, system?, max_tokens?, temperature?} 或 {messages:[...]}

        直接打模型，不注入人设/历史/背景，也不念出来。
        """
        payload, _ = await _read_body(request)
        ctrl = _ctrl()
        llm = getattr(ctrl, "llm_client", None)
        if llm is None:
            return _err("Controller 没有 LLM 客户端")

        msgs = payload.get("messages")
        if not isinstance(msgs, list) or not msgs:
            text = str(payload.get("text") or "").strip()
            if not text:
                return _err("text 为空")
            system = payload.get("system")
            if system is None:
                system = DEFAULT_SOLO_SYSTEM
            msgs = []
            if str(system).strip():
                msgs.append({"role": "system", "content": str(system)})
            msgs.append({"role": "user", "content": text})

        kw = {}
        if payload.get("max_tokens"):
            try:
                kw["max_tokens"] = max(1, int(payload["max_tokens"]))
            except (TypeError, ValueError):
                pass
        if payload.get("temperature") is not None:
            try:
                kw["temperature"] = float(payload["temperature"])
            except (TypeError, ValueError):
                pass

        t0 = time.time()
        try:
            reply = await run_in_threadpool(llm.chat, msgs, **kw)
        except Exception as e:
            return _err(f"调用模型出错：{type(e).__name__}: {e}")
        elapsed = round(time.time() - t0, 2)

        if reply is None:
            return _err("模型没有返回内容（可能超时、端点不通或额度用完）",
                        elapsed=elapsed)
        try:
            backend = llm.backend_label()
        except Exception:
            backend = ""
        return {
            "ok": True,
            "text": reply,
            "reasoning": getattr(llm, "last_reasoning", "") or "",
            "backend": backend,
            "model": getattr(getattr(llm, "cfg", None), "model", ""),
            "elapsed": elapsed,
            "chars": len(reply),
        }

    # --------------------------------------------------------
    # ASR：只做识别
    # --------------------------------------------------------

    @app.post("/api/solo/asr")
    async def solo_asr(request: Request):
        """{engine?: "whisper"|"qwen", lang?, mic?: 秒数|true, file?/audio_b64?/path?}

        - engine 不传 = 跟着启动页「离线识别」的选择（默认自动挑，通常 qwen）
          显式给 whisper（快）/ qwen（准，慢 3 倍多）则以请求为准
        - 输入三选一：上传文件 / audio_b64 / path（本机已有音频）
        - mic 给了就现场录音 seconds 秒（默认 8 秒）
        """
        payload, upload = await _read_body(request)
        engine = str(payload.get("engine") or _offline_engine()).lower()
        if engine not in ("whisper", "qwen"):
            return _err('engine 只能是 "whisper" 或 "qwen"')
        lang = str(payload.get("lang") or "").strip()
        script = ASR_UTILS / ("transcribe_qwen.py" if engine == "qwen"
                              else "transcribe.py")
        if not script.is_file():
            return _err(f"找不到识别脚本：{script}")

        tmp_path: Optional[Path] = None
        audio_path = ""
        mic_seconds = None

        if upload:
            SOLO_TMP.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="solo_", suffix=".wav",
                                        dir=str(SOLO_TMP))
            os.close(fd)
            tmp_path = Path(name)
            tmp_path.write_bytes(upload)
            audio_path = str(tmp_path)
        elif payload.get("audio_b64") or payload.get("audio"):
            raw = _b64_bytes(str(payload.get("audio_b64") or payload.get("audio")))
            if raw is None:
                return _err("audio_b64 解不开")
            SOLO_TMP.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="solo_", suffix=".wav",
                                        dir=str(SOLO_TMP))
            os.close(fd)
            tmp_path = Path(name)
            tmp_path.write_bytes(raw)
            audio_path = str(tmp_path)
        elif payload.get("path"):
            p = Path(str(payload["path"]))
            if not p.is_file():
                return _err(f"文件不存在：{p}")
            audio_path = str(p)
        else:
            mic_seconds = _as_seconds(payload.get("mic") or payload.get("seconds"))

        cmd = [sys.executable, str(script)]
        if audio_path:
            cmd += ["--audio", audio_path]
        else:
            cmd += ["--mic", "--seconds", str(mic_seconds)]
        if lang:
            cmd += ["--lang", lang]
        if payload.get("threads"):
            cmd += ["--threads", str(int(payload["threads"]))]
        if engine == "qwen" and payload.get("ngl") is not None:
            cmd += ["--ngl", str(int(payload["ngl"]))]

        timeout = float(payload.get("timeout") or (900 if engine == "qwen" else 300))
        try:
            p, elapsed = await run_in_threadpool(_run_script, cmd, timeout)
        except subprocess.TimeoutExpired:
            return _err(f"识别超时（超过 {timeout:.0f} 秒）", engine=engine)
        except Exception as e:
            return _err(f"识别进程起不来：{type(e).__name__}: {e}")
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

        obj = _last_json_line(p.stdout)
        if obj is None:
            tail = (p.stderr or p.stdout or "").strip().splitlines()[-6:]
            return _err("识别没有输出结果",
                        engine=engine,
                        returncode=p.returncode,
                        detail=" / ".join(tail)[-600:],
                        elapsed=round(elapsed, 2))

        out = {"ok": True, "engine": engine,
               "text": obj.get("text") or "",
               "lang": obj.get("lang") or lang or "",
               "elapsed": round(elapsed, 2)}
        for k in ("audio_sec", "infer_sec", "rtf"):
            if obj.get(k) is not None:
                out[k] = obj[k]
        if not out["text"]:
            out["hint"] = "识别结果是空的：可能没声音、说太短，或语言猜错了"
        return out

    # --------------------------------------------------------
    # TTS：只做合成
    # --------------------------------------------------------

    def _tts_for(voice: str):
        """返回 (TTSClient, error)。优先用正式播报那个已加载好的 worker。"""
        if not TTS_OK:
            return None, _err("TTS 客户端导入失败："
                              f"{globals().get('_TTS_IMPORT_ERR', '')}")
        base = getattr(_ctrl(), "tts", None)
        want = (voice or "").strip()
        if base is not None and getattr(base, "available", False) is True:
            cur = getattr(getattr(base, "cfg", None), "voice", "") or ""
            if not want or want.lower() == cur.lower():
                return base, None
            want = want or cur
        if not want:
            want = getattr(_TTS_DEFAULTS, "voice", "Yuewen") or "Yuewen"

        with _TTS_LOCK:
            cli = _EXTRA_TTS.get(want)
            if cli is None:
                cfg = TTSConfig(voice=want, play=False,
                                out_dir=str(ROOT / "data" / "tts_data" / "solo"))
                cli = TTSClient(cfg)
                _EXTRA_TTS[want] = cli
        if not cli.available:
            return None, _err("TTS 起不来（检查 env-ai 的 python 和 tts_worker.py）")
        return cli, None

    @app.post("/api/solo/tts")
    async def solo_tts(request: Request):
        """{text, voice?, play?}  —— 只合成，默认不发声。

        超过 40 字会自动切句逐句合成，返回每个 wav 的路径与总时长。
        """
        payload, _ = await _read_body(request)
        text = str(payload.get("text") or "").strip()
        if not text:
            return _err("text 为空")
        play = bool(payload.get("play"))
        voice = str(payload.get("voice") or "").strip()

        cli, err = _tts_for(voice)
        if cli is None:
            return err

        chunks = _cap_sentence_len(split_sentences(text)) or [text[:40]]
        t0 = time.time()
        items = []
        for ch in chunks:
            r = await run_in_threadpool(cli.synthesize_once, ch, play)
            items.append({"text": ch, **r})
        total = round(time.time() - t0, 2)

        ok_items = [i for i in items if i.get("ok")]
        if not ok_items:
            return _err("合成失败", voice=getattr(cli.cfg, "voice", ""),
                        items=items, elapsed=total)

        dur = 0.0
        for i in ok_items:
            try:
                dur += float(i.get("dur") or 0.0)
            except (TypeError, ValueError):
                pass
        return {
            "ok": True,
            "voice": getattr(cli.cfg, "voice", ""),
            "play": play,
            "elapsed": total,
            "audio_sec": round(dur, 2),
            "rtf": round(total / dur, 2) if dur > 0 else None,
            "count": len(ok_items),
            "items": items,
        }

    # --------------------------------------------------------
    # CV：只做视觉
    # --------------------------------------------------------

    @app.post("/api/solo/cv")
    async def solo_cv(request: Request):
        """{camera?: true} 或上传图片 / {image_b64}

        有图片就识别这张图；camera=true 就现抓一帧再识别。
        """
        payload, upload = await _read_body(request)
        data = upload
        if data is None:
            data = _b64_bytes(str(payload.get("image_b64")
                                  or payload.get("image") or ""))
        if data is None and payload.get("camera"):
            try:
                r = requests.get(f"{cv_base}/snapshot", timeout=10)
            except Exception as e:
                return _err(f"CV 连不上（{type(e).__name__}）")
            if r.status_code != 200 or not r.content:
                return _err("抓不到画面：CV 没启动摄像头？",
                            status=r.status_code)
            data = r.content
        if data is None:
            return _err("需要上传图片 / image_b64 / camera:true 之一")

        t0 = time.time()
        try:
            r = requests.post(
                f"{cv_base}/recognize",
                files={"file": ("solo.jpg", data, "image/jpeg")},
                timeout=90,
            )
        except Exception as e:
            return _err(f"CV 连不上（{type(e).__name__}）")
        elapsed = round(time.time() - t0, 2)

        if r.status_code != 200:
            return _err(f"CV 返回 {r.status_code}", detail=r.text[:300])
        try:
            result = r.json()
        except Exception:
            return _err("CV 返回的不是 JSON", detail=r.text[:300])
        if isinstance(result, dict):
            result.setdefault("ok", True)
            result["elapsed"] = elapsed
        return result

    print(f"{_ts()} [solo] 单项调用已挂载：/api/solo/{{caps,llm,asr,tts,cv}}")
