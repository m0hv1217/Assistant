# -*- coding: utf-8 -*-
"""启动器 Web 服务（:8090）——启动前选模型/开关，并显示资源占用清单。"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response, StreamingResponse)
from pydantic import BaseModel

from launcher import config_store as cs
from launcher import estimate as est

ROOT = Path(__file__).resolve().parents[1]
INDEX = Path(__file__).resolve().parent / "index.html"
SNN_PY = ROOT / "Assistant-activate-here.bat"  # 仅用于提示，不用它执行
# 语音（TTS）跑在独立的 env-ai 环境里
TTS_PYTHON = r"<ENV_AI>\Scripts\python.exe"

app = FastAPI(title="Assistant 启动器", docs_url=None, redoc_url=None)

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_logs: list[str] = []
_log_q: "queue.Queue[str]" = queue.Queue(maxsize=2000)


def _pump(proc: subprocess.Popen) -> None:
    """读取子进程输出到环形缓冲 + 广播给 SSE 订阅者。"""
    global _proc
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            with _lock:
                _logs.append(line)
                del _logs[:-800]
            try:
                _log_q.put_nowait(line)
            except queue.Full:
                pass
    except Exception:
        pass
    finally:
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        with _lock:
            if _proc is proc:
                _proc = None
        try:
            _log_q.put_nowait("[启动器] 服务已退出")
        except queue.Full:
            pass


def _running() -> bool:
    with _lock:
        return _proc is not None and _proc.poll() is None


def _build_state() -> dict:
    st = cs.current_state()
    launcher = st["launcher"]
    cfg = {
        "services": launcher.get("services", {}),
        "llm": {**launcher.get("llm", {}),
                "model_path": str(cs.LLAMACPP / (launcher.get("llm", {}).get("model") or "")),
                # 密钥只给打码版，明文永不出后端
                "api_key_masked": cs.mask_key(
                    str((launcher.get("llm") or {}).get("api_key") or "")),
                "api_key": ""},
        "cv": {"face": st["models"]["face"],
               "affect": st["toggles"]["affect"],
               "affect_device": st["toggles"]["affect_device"],
               "yolo": st["toggles"]["yolo"]},
        "asr": {"ser": st["toggles"]["ser"], "speaker": st["toggles"]["speaker"]},
    }
    # 外部 API 模式不启动本机模型 → 估算里把 LLM 记 0（否则清单一直显示 2.5 GB）
    try:
        if str((launcher.get("llm") or {}).get("backend") or "local").lower() in (
                "openai", "api", "external"):
            cfg.setdefault("services", {})["llm"] = False
    except Exception:
        pass
    res = est.estimate(cfg, {})

    # 送给前端前把密钥换成打码版：明文永不出后端
    llm_out = dict(st.get("launcher", {}).get("llm") or {})
    llm_out["api_key_masked"] = cs.mask_key(str(llm_out.get("api_key") or ""))
    llm_out["api_key"] = ""
    st_launcher = dict(st.get("launcher") or {})
    st_launcher["llm"] = llm_out

    # 识别模型：配置里存的可能是已经不能用/根本不是识别模型的目录（比如选到 ASR/models/vad），
    # 这种要在界面上说出来，不能让主链路静默退回默认。
    asr_models = cs.list_asr_models()
    asr_saved = str((st.get("models") or {}).get("asr") or "")
    asr_ok = (not asr_saved) or any(m["id"] == asr_saved for m in asr_models)

    # 音色清单按引擎分组、**每次现取**（2026-12-05 用户要求：页面不许把"哪个引擎有哪些音色"
    # 写死在 JS 里，一律从这张表读；加引擎时只改 config/tts_voices.json，页面不用动）。
    engines = cs.list_tts_engines()
    voices_by_engine: dict[str, list] = {}
    for _e in engines:
        # 每个引擎现取自己的音色；页面只按 key 取，不认识就在这里说（页面里不写死清单）
        voices_by_engine[_e["id"]] = cs.list_engine_voices(_e["id"])

    return {"ok": True, "running": _running(), **st,
            "launcher": st_launcher,
            "resource": res,
            "tts_engines": engines,
            "voices_by_engine": voices_by_engine,
            "gsv_voices": cs.list_gsv_voices(),
            "api_voices": cs.list_engine_voices("api"),   # DeepSeek 官方 TTS（stella / tide）
            "larynx_voices": cs.list_engine_voices("larynx"),  # rustlarynx 实验档（12 个声线）
            "tts_voices": cs.list_tts_voices(),      # MOSS 预置音色（**只给 MOSS 用**，别再往别的引擎上套）
            "asr_models": asr_models,
            "asr_model_saved": asr_saved,
            "asr_model_ok": asr_ok,
            "langs": cs.list_langs(),
            "asr_language": cs.current_asr_language(),
            "backup_dir": str(ROOT / ".dsh-dev"),
            "ui_build": ui_build()}


def ui_build() -> str:
    """页面版本号 = index.html 的修改时间。

    用来发现"用户那张标签页还是旧的"：页面加载时把自己那份版本号记下来，
    之后每 15 秒问一次 /api/ui-build；对不上就顶部弹一条「界面已更新，点这里刷新」。
    没有它的话，旧页面会静悄悄地把别的引擎的音色列出来（2026-12-04 用户就撞了这个）。
    """
    try:
        return str(int(INDEX.stat().st_mtime))
    except Exception:
        return "0"


@app.get("/api/ui-build")
def api_ui_build() -> dict:
    return {"build": ui_build()}


# ---------------------------------------------------------------- 提示词（外置文件）
class PromptPayload(BaseModel):
    system: str | None = None        # 人设 + 规则（config/prompts/system.md）
    no_camera: str | None = None     # 没有画面时追加那段
    user_card: str | None = None     # 用户消息骨架（含 {{history}} 等占位）
    intent: str | None = None        # 意图整理器（把 ASR 碎片拼成一句）用的提示词
    layout: dict | None = None       # 段标题 + 字数上限


def _prompt_store():
    """拿 Controller 那份提示词仓库（单例），保证界面和控制器读写同一批文件。"""
    import sys as _sys
    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from Controller.prompts import get_prompt_store
    return get_prompt_store()


@app.get("/api/prompt")
def api_prompt_get() -> dict:
    """读当前提示词（含文件路径、是否为空、有没有告警）。"""
    try:
        return _prompt_store().snapshot()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@app.post("/api/prompt")
def api_prompt_save(p: PromptPayload) -> dict:
    """保存提示词到 config/prompts/ —— 原子写，控制器下一句话就生效（不用重启）。"""
    try:
        store = _prompt_store()
        res = store.save(system=p.system, no_camera=p.no_camera,
                         user_card=p.user_card, layout=p.layout,
                         intent=p.intent)
        res["layouts"] = store.layout
        return res
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@app.post("/api/prompt/reset")
def api_prompt_reset() -> dict:
    """恢复默认提示词（覆盖用户改过的内容）。"""
    try:
        return _prompt_store().reset()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@app.get("/", response_class=HTMLResponse)
def index():
    # no-store：页面每次现读文件，但不能让浏览器缓存住 —— 否则改完界面
    # 用户刷新还是旧 JS（2026-12-04 就是这么让「引擎+音色」错配进来的）。
    # 另外把当前版本号注入页面里，供页面自己做"我是不是旧的"这项自检。
    html = INDEX.read_text(encoding="utf-8").replace("__UI_BUILD__", ui_build())
    return HTMLResponse(html, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/state")
def api_state():
    try:
        return _build_state()
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


class RescanPayload(BaseModel):
    dirs: list[str] | None = None


class SavePayload(BaseModel):
    services: dict | None = None
    llm: dict | None = None
    cv: dict | None = None
    asr: dict | None = None
    tts: dict | None = None
    models: dict | None = None
    preset: str | None = None
    start_order: str | None = None
    model_dirs: list[str] | None = None
    lang: str | None = None


@app.get("/api/services")
def api_services() -> dict:
    """各服务的端口探测（状态灯用）。TCP 连接即可，不查业务接口。"""
    import socket

    st = cs.current_state()
    services = (st.get("launcher") or {}).get("services") or {}
    items = [
        {"key": "cv",   "name": "CV",         "port": 8100, "enabled": bool(services.get("cv", False))},
        {"key": "asr",  "name": "ASR",        "port": 8201, "enabled": bool(services.get("asr", True))},
        {"key": "llm",  "name": "LLM",        "port": 8080, "enabled": bool(services.get("llm", True))},
        {"key": "ctrl", "name": "Controller", "port": 8095, "enabled": True},
        {"key": "tts",  "name": "TTS",        "port": 0,    "enabled": bool(services.get("tts", True))},
    ]

    def _up(port: int) -> bool:
        if not port:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except Exception:
            return False

    for it in items:
        it["up"] = _up(it["port"])
    # TTS 没有独立端口，用 Controller 是否在跑来近似（它自启 worker）
    for it in items:
        if it["key"] == "tts":
            it["up"] = _up(8095) and it["enabled"]
    ready = all(it["up"] for it in items if it["enabled"])
    return {"ok": True, "ready": ready, "running": _running(), "items": items}


@app.post("/api/save")
def api_save(p: SavePayload):
    try:
        d = p.model_dump(exclude_none=True)
        note = _cure_tts_pair(d)
        r = cs.save_all(d)
        lang = (d.get("asr") or {}).get("language")
        if lang:
            cs.save_asr_language(str(lang))
        out = {"ok": True, "state": _build_state()}
        if note:
            out["note"] = note
        return out
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


def _cure_tts_pair(d: dict) -> str:
    """保存前把「引擎 + 音色」改成对得上的组合，返回一句说明（没改就返回空串）。

    为什么要有这一步：两个引擎的音色 key 完全不通用（MOSS 是 Yuewen，
    GPT-SoVITS 是 voice_a_cn，API 是 stella）。页面万一还开着旧版（浏览器
    缓存 / 改完没刷新），就会把 gsv + Yuewen 这种组合写进 launcher.json，
    运行时只能由 Controller 悄悄换成默认音色 —— 用户看到的就是"我选的音色
    不见了"。所以由服务端兜底，并且把改了什么明说出来。
    """
    tts = d.get("tts") or {}
    if not tts:
        return ""
    reg = cs.load_tts_registry()
    voices = reg.get("voices") or {}
    engines = reg.get("engines") or {}

    # 2026-12-04：页面没带 engine 时（旧页面 / 只改了音色），用当前已保存的引擎
    # 来判。否则老页面一保存就把「gsv + Yuewen」写回去，运行时只好悄悄换成默认音色，
    # 用户看到的就是"我选了 MOSS 却没声音"。
    eng = str(tts.get("engine") or "").strip()
    if not eng:
        try:
            eng = str((cs.load_launcher().get("tts") or {}).get("engine") or "")
        except Exception:
            eng = ""
    if not eng:
        return ""
    voice = str(tts.get("voice") or "").strip()

    if eng == "moss":
        # MOSS 音色不在注册表里（是从它运行时代码扫的），注册表查不到不算错
        return ""

    if voice:
        owner = str((voices.get(voice) or {}).get("engine") or "")
        if owner == eng:
            return ""
        fixed = str((engines.get(eng) or {}).get("voice") or "")
        if not fixed:
            fixed = next((k for k, v in voices.items()
                          if str(v.get("engine") or "") == eng and v.get("ready")), "")
        if not fixed:
            return ""
        tts["voice"] = fixed
        return (f"音色 {voice} 不属于引擎 {eng}"
                f"（{'属于 ' + owner if owner else '注册表里没有它'}），已改成该引擎的默认音色 {fixed}")
    return ""


@app.post("/api/rescan")
def api_rescan(p: RescanPayload | None = None):
    """重新扫描模型目录（可带临时目录，不写配置）。"""
    try:
        dirs = (p.dirs or []) if p else []
        return {"ok": True, "llm": cs.list_llm_models(dirs),
                "tts": cs.list_tts_voices(), "asr": cs.list_asr_models()}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/preset/{name}")
def api_preset(name: str):
    return cs.apply_preset(name)


class StartPayload(BaseModel):
    dry_run: bool = False


@app.post("/api/start")
def api_start(p: StartPayload):
    global _proc
    with _lock:
        if _proc is not None and _proc.poll() is None:
            return {"ok": False, "error": "已经在运行中"}
    cmd = [sys.executable, str(ROOT / "start_all.py")]
    if p.dry_run:
        cmd.append("--dry-run")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
    with _lock:
        _proc = proc
        _logs.clear()
    threading.Thread(target=_pump, args=(proc,), daemon=True).start()
    return {"ok": True, "pid": proc.pid, "cmd": " ".join(cmd)}


@app.post("/api/stop")
def api_stop():
    global _proc
    with _lock:
        proc = _proc
    if proc is None or proc.poll() is not None:
        return {"ok": True, "note": "没有在运行"}
    try:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "note": "已停止"}


@app.get("/api/audio-devices")
def api_audio_devices() -> dict:
    """列出可用的"真实"输出声卡（跳过 Steam/虚拟设备），给启动页下拉用。"""
    import subprocess

    code = (
        "import json,sounddevice as sd\n"
        "skip=('steam','virtual','nvidia','vb-audio','voicemeeter','obs',"
        "'sound mapper','\u4e3b\u58f0\u97f3\u9a71\u52a8\u7a0b\u5e8f')\n"
        "out=[]\n"
        "try:\n"
        "    dflt=sd.default.device[1]\n"
        "except Exception:\n"
        "    dflt=-1\n"
        "for i,d in enumerate(sd.query_devices()):\n"
        "    if d['max_output_channels']<2: continue\n"
        "    nm=d['name']\n"
        "    if any(s in nm.lower() for s in skip): continue\n"
        "    out.append({'index':i,'name':nm,'default':i==dflt})\n"
        "print(json.dumps(out,ensure_ascii=False))\n"
    )
    py = str(cs.DEFAULTS.get("_tts_python") or "")
    if not py:
        import sys
        py = sys.executable
    try:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        r = subprocess.run([py, "-c", code], capture_output=True, timeout=25, env=env)
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        items = __import__("json").loads(out or "[]")
    except Exception:
        items = []
    return {"ok": True, "items": items}


class ApiTestPayload(BaseModel):
    api_base: str | None = None
    api_key: str | None = None


@app.post("/api/api-test")
def api_api_test(p: ApiTestPayload) -> dict:
    """测试外部 OpenAI 兼容服务：能不能连上、有哪些模型可用。

    只做一次只读的 GET /v1/models，不保存任何东西；密钥不回传。
    """
    import json as _json
    import urllib.error
    import urllib.request

    base = (p.api_base or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "error": "请先填接口地址"}
    # 容错：用户可能填了 .../v1，也可能没填
    if base.endswith("/v1"):
        base = base[:-3]
    url = f"{base}/v1/models"

    key = (p.api_key or "").strip()
    if not key:      # 留空 → 沿用已保存的密钥（界面上看不见明文）
        key = str((cs.load_launcher().get("llm") or {}).get("api_key") or "")

    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", f"Bearer {key}")

    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:160]
        except Exception:
            pass
        if e.code in (401, 403):
            return {"ok": False, "error": "密钥不对（服务器拒绝了）", "detail": detail,
                    "elapsed": round(time.time() - t0, 2)}
        return {"ok": False, "error": f"服务器返回 HTTP {e.code}", "detail": detail,
                "elapsed": round(time.time() - t0, 2)}
    except Exception as e:
        return {"ok": False, "error": f"连不上（{type(e).__name__}）",
                "detail": "地址写错 / 没联网 / 需要代理 都可能",
                "elapsed": round(time.time() - t0, 2)}

    models: list[str] = []
    try:
        data = _json.loads(body)
        for m in (data.get("data") or []):
            mid = m.get("id") if isinstance(m, dict) else None
            if mid:
                models.append(str(mid))
    except Exception:
        return {"ok": False, "error": "连上了，但返回的不是模型列表",
                "detail": body[:120], "elapsed": round(time.time() - t0, 2)}

    models = sorted(set(models))
    return {"ok": True, "models": models, "count": len(models),
            "base": base, "key_used": bool(key),
            "elapsed": round(time.time() - t0, 2)}


class TtsPreviewPayload(BaseModel):
    voice: str | None = None
    text: str | None = None
    no_cache: bool = False
    engine: str | None = None          # moss（默认）/ gsv / api（DeepSeek）/ larynx（实验）


def _preview_engine(engine: str, voice: str, text: str) -> dict:
    """用指定引擎合成一句并播放：复用项目自己的播报客户端，不另写一套。"""
    reg = cs.load_tts_registry()
    eng = (reg.get("engines") or {}).get(engine) or {}
    if not eng:
        return {"ok": False, "error": f"音色清单里没有 {engine} 引擎"}
    if engine == "api":
        ok, why = cs._deepseek_tts_ready()
        if not ok:
            return {"ok": False, "error": f"DeepSeek 的 TTS 现在用不了：{why}"}
    default_voice = str(eng.get("voice") or "").strip()
    if not default_voice and engine == "gsv":
        default_voice = str(reg.get("default_voice") or "voice_a_cn")
    v = voice or default_voice
    t0 = time.time()
    try:
        import sys as _sys
        if str(ROOT) not in _sys.path:
            _sys.path.insert(0, str(ROOT))
        from Controller.output.tts_client import TTSClient, TTSConfig
        cfg = TTSConfig(enabled=True, voice=v, python=eng.get("python", ""),
                        tts_root=eng.get("tts_root", ""),
                        worker_script=eng.get("worker", ""),
                        play=True,
                        load_timeout_sec=60.0 if engine == "api" else 300.0)
        client = TTSClient(cfg)
        if not client.available:
            return {"ok": False,
                    "error": "播报客户端没准备好（看 data/tts_data/tts_worker.err）"}
        sample = (text or "").strip() or \
            "先帝创业未半而中道崩殂，今天下三分，益州疲弊，此诚危急存亡之秋也。"
        res = client.synthesize_once(sample, play=True)
        client.close()
        res["elapsed"] = round(time.time() - t0, 1)
        res["voice"] = v
        res["engine"] = engine
        return res
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "elapsed": round(time.time() - t0, 1)}


@app.post("/api/tts/preview")
def api_tts_preview(p: TtsPreviewPayload) -> dict:
    """试听当前音色：用 env-ai 的 python 跑 TTS/preview_voice.py（合成 + 播放）。

    首次要加载模型（冷启 60–90 秒），之后走缓存几乎瞬时；用缓存时也会重新播放。
    """
    import json as _json

    eng = (p.engine or "").strip().lower()
    if eng in ("gsv", "api", "larynx"):
        return _preview_engine(eng, (p.voice or "").strip(), (p.text or "").strip())

    voice = (p.voice or "").strip() or "Yuewen"
    script = ROOT / "TTS" / "preview_voice.py"
    if not script.is_file():
        return {"ok": False, "error": f"找不到试听脚本：{script}"}
    py = Path(TTS_PYTHON)
    if not py.is_file():
        return {"ok": False, "error": f"找不到语音环境的 python：{py}"}

    cmd = [str(py), str(script), "--voice", voice]
    if (p.text or "").strip():
        cmd += ["--text", p.text.strip()]
    if p.no_cache:
        cmd.append("--no-cache")

    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=420)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "试听超时（超过 7 分钟）",
                "elapsed": round(time.time() - t0, 1)}

    out = {}
    for line in reversed((r.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                out = _json.loads(line)
                break
            except Exception:
                continue
    if not out:
        tail = ((r.stderr or "").strip().splitlines() or ["(无输出)"])[-1]
        return {"ok": False, "error": f"试听失败：{tail[:160]}",
                "elapsed": round(time.time() - t0, 1)}
    out["elapsed"] = round(time.time() - t0, 1)
    if not out.get("ok"):
        out.setdefault("error", "合成或播放失败")
    return out


# ============================================================
# 档案管理（对象档案 / 声纹 / 照片）
# ============================================================

def _profile_store():
    """惰性导入，避免启动器启动时就加载 numpy / 声纹模型。"""
    import sys as _sys

    if str(ROOT) not in _sys.path:
        _sys.path.insert(0, str(ROOT))
    from profiles.store import get_profile_store

    return get_profile_store()


def _pcm16_from_b64(pcm_b64: str, sample_rate: int):
    """浏览器给的 base64 PCM（float32 或 int16）→ 16k int16 numpy。"""
    import base64

    import numpy as np

    try:
        raw = base64.b64decode((pcm_b64 or "").split(",")[-1])
    except Exception:
        raise ValueError("音频数据解不开（不是合法的 base64）")
    if not raw:
        raise ValueError("没收到音频数据")
    if len(raw) % 4:
        raise ValueError("音频数据不完整（不是 float32 PCM）")
    f32 = np.frombuffer(raw, dtype=np.float32)
    if f32.size == 0:
        raise ValueError("音频是空的")
    peak = float(np.max(np.abs(f32)))
    if peak > 1.5:                       # 万一前端发的是 int16
        g = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    else:
        g = f32.astype(np.float32)
    sr = int(sample_rate or 16000)
    if sr != 16000:
        n = int(len(g) * 16000 / sr)
        idx = np.linspace(0, len(g) - 1, n)
        g = np.interp(idx, np.arange(len(g)), g).astype(np.float32)
    return np.clip(g * 32767.0, -32768, 32767).astype(np.int16)


def _img_bytes(img_b64: str):
    """页面传的 dataURL / 纯 base64 → 原始图片字节；空内容返回 None。"""
    import base64

    s = (img_b64 or "").strip()
    if not s:
        return None
    s = s.split(",", 1)[-1]           # 去掉 data:image/png;base64, 前缀
    try:
        raw = base64.b64decode(s)
    except Exception:
        return None
    return raw if len(raw) >= 64 else None


class ProfilePayload(BaseModel):
    display_name: str
    aliases: list[str] | None = None
    gender: str | None = None
    birth: str | None = None
    relation: str | None = None
    note: str | None = None
    voice_binding: str | None = None


class ProfilePatch(BaseModel):
    display_name: str | None = None
    aliases: list[str] | None = None
    gender: str | None = None
    birth: str | None = None
    relation: str | None = None
    note: str | None = None
    voice_binding: str | None = None
    enabled: bool | None = None


class ProfileMergePayload(BaseModel):
    from_id: int
    to_id: int
    confirm: bool = False


class SamplePayload(BaseModel):
    pcm_b64: str
    sample_rate: int = 48000
    device: str = ""


class CsvPayload(BaseModel):
    csv_text: str = ""


class ZipPayload(BaseModel):
    zip_b64: str = ""


class FacePayload(BaseModel):
    img_b64: str
    filename: str = ""
    label: str = ""          # 哪个角度/部位（正面、左转、戴眼镜…），只做标注


class FaceGuideItem(BaseModel):
    key: str = ""
    label: str = ""
    arrow: str = ""
    tip: str = ""
    required: bool = False
    sec: float = 3.0


class FaceGuidePayload(BaseModel):
    items: list[FaceGuideItem] = []


@app.get("/profile", response_class=HTMLResponse)
def profile_page():
    page = ROOT / "launcher" / "profile.html"
    if not page.is_file():
        return HTMLResponse("<h1>缺少 launcher/profile.html</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/people")
def people_redirect():
    return RedirectResponse("/profile", status_code=307)


@app.get("/api/profiles")
def api_profiles():
    try:
        return {"ok": True, "profiles": _profile_store().list_profiles()}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles")
def api_profile_create(p: ProfilePayload):
    try:
        d = p.model_dump(exclude_none=True)
        name = d.pop("display_name")
        person = _profile_store().create(name, **d)
        return {"ok": True, "profile": person}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles/{pid}")
def api_profile_get(pid: int):
    p = _profile_store().get(pid)
    if not p:
        return {"ok": False, "error": "没有这个人"}
    return {"ok": True, "profile": p}


@app.patch("/api/profiles/{pid}")
def api_profile_patch(pid: int, p: ProfilePatch):
    try:
        d = p.model_dump(exclude_none=True)
        if "enabled" in d:
            d["enabled"] = 1 if d["enabled"] else 0
        person = _profile_store().update(pid, **d)
        if not person:
            return {"ok": False, "error": "没有这个人"}
        return {"ok": True, "profile": person}
    except ValueError as e:
        return {"ok": False, "error": str(e)}


@app.delete("/api/profiles/{pid}")
def api_profile_delete(pid: int):
    ok = _profile_store().delete(pid)
    return {"ok": ok}


@app.post("/api/profiles-merge")
def api_profiles_merge(p: ProfileMergePayload):
    """合并重复档案：把 from_id 并进 to_id（from_id 被删除）。

    confirm 不为 true 只返回预览（样本数/别名/冲突/头像规则），不执行。
    """
    try:
        store = _profile_store()
        if p.from_id == p.to_id:
            return JSONResponse(
                {"ok": False, "error": "不能把档案合并到自己（from_id 与 to_id 相同）"}, 400)
        if not store.get(p.from_id):
            return JSONResponse(
                {"ok": False, "error": f"找不到要合并的档案（from_id={p.from_id}）"}, 404)
        if not store.get(p.to_id):
            return JSONResponse(
                {"ok": False, "error": f"找不到目标档案（to_id={p.to_id}）"}, 404)
        return store.merge(p.from_id, p.to_id, confirm=bool(p.confirm))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, 400)
    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": f"合并失败：{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles/{pid}/samples")
def api_profile_add_sample(pid: int, p: SamplePayload):
    try:
        if not _profile_store().get(pid):
            return {"ok": False, "error": "没有这个人"}
        audio = _pcm16_from_b64(p.pcm_b64, p.sample_rate)
        r = _profile_store().add_voice_sample(pid, audio, device=p.device or "")
        return {"ok": True, "sample": r}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles/{pid}/asset")
def api_profile_asset(pid: int, path: str):
    """给页面看照片/头像用：只允许读 data/profiles 下面的文件。"""
    try:
        from profiles.store import PROFILES_DIR

        root = PROFILES_DIR.resolve()
        target = (ROOT / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return JSONResponse({"ok": False, "error": "不允许读这个文件"}, 403)
        return FileResponse(str(target))
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles/{pid}/voice/{filename}")
def api_profile_voice_file(pid: int, filename: str):
    """试听某段声纹的原始 wav：只允许读 PROFILES_DIR/<pid>/voice/ 下的文件。"""
    try:
        from profiles.store import PROFILES_DIR

        raw_name = filename or ""
        name = Path(raw_name).name
        if (not name or name != raw_name
                or any(ch in raw_name for ch in ("/", "\\", ":"))):
            return JSONResponse({"ok": False, "error": "文件名不合法"}, 400)
        if not name.lower().endswith(".wav"):
            return JSONResponse({"ok": False, "error": "试听只支持 wav 录音"}, 400)
        # 只允许读该档案声纹样本登记过的 wav，不能顺着文件名读 .npy 等其它文件
        allowed = {Path(str(s.get("wav_path") or "")).name
                   for s in _profile_store().list_samples(pid, "voice")
                   if s.get("wav_path")}
        if name not in allowed:
            return JSONResponse(
                {"ok": False, "error": "这段录音不在声纹样本里（或没保存原始录音）"}, 404)
        root = PROFILES_DIR.resolve()
        target = (PROFILES_DIR / str(pid) / "voice" / name).resolve()
        if not target.is_relative_to(root):
            return JSONResponse({"ok": False, "error": "不允许读这个文件"}, 403)
        if not target.is_file():
            return JSONResponse(
                {"ok": False, "error": "这段录音文件不在（可能已删除或没保存原始录音）"}, 404)
        return FileResponse(str(target), media_type="audio/wav")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles/{pid}/faces")
def api_profile_add_face(pid: int, p: FacePayload):
    """传一张人脸照片：当场检测+抽向量，认不出脸就不收（让人改用头像）。"""
    try:
        import base64

        if not _profile_store().get(pid):
            return {"ok": False, "error": "没有这个人"}
        raw = _img_bytes(p.img_b64)
        if raw is None:
            return {"ok": False, "error": "图片内容是空的"}
        r = _profile_store().add_face_image(pid, data=raw,
                                            filename=p.filename or "upload.jpg",
                                            label=p.label or "")
        return {"ok": True, "face": r,
                "hint": "" if r.get("faces") == 1 else (r.get("note") or "")}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles/{pid}/avatar")
def api_profile_avatar(pid: int, p: FacePayload):
    """设头像：图标、卡通、风景都收，不做人脸检测、不进人脸库。"""
    try:
        if not _profile_store().get(pid):
            return {"ok": False, "error": "没有这个人"}
        raw = _img_bytes(p.img_b64)
        if raw is None:
            return {"ok": False, "error": "图片内容是空的"}
        r = _profile_store().set_avatar(pid, data=raw,
                                        filename=p.filename or "avatar.png")
        return {"ok": True, **r}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.delete("/api/profiles/{pid}/avatar")
def api_profile_avatar_clear(pid: int):
    try:
        return {"ok": _profile_store().clear_avatar(pid)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles/{pid}/faces/{sid}/extract")
def api_profile_face_extract(pid: int, sid: int):
    """给老照片补抽人脸向量（导入时没抽的那种）。"""
    try:
        return {"ok": True, "face": _profile_store().extract_face(sid)}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles/{pid}/faces/{sid}/avatar")
def api_profile_face_as_avatar(pid: int, sid: int):
    """把档案里已有的一张图设成头像（图标也能设，不参与识别）。"""
    try:
        store = _profile_store()
        row = next((s for s in store.list_samples(pid, "face") if s["id"] == sid), None)
        if not row:
            return {"ok": False, "error": "没有这张照片"}
        img = ROOT / row["img_path"]
        if not img.is_file():
            return {"ok": False, "error": "照片文件不见了"}
        return {"ok": True, **store.set_avatar(pid, src_path=str(img),
                                               filename=img.name)}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles-face-test")
def api_profiles_face_test(p: FacePayload):
    """拿一张脸测：最像库里谁（人脸试测，不动库）。"""
    try:
        from profiles.store import detect_faces

        raw = _img_bytes(p.img_b64)
        if raw is None:
            return {"ok": False, "error": "图片内容是空的"}
        faces, note = detect_faces(raw)
        if not faces:
            return {"ok": False, "error": note, "faces": 0}
        hit = _profile_store().match_face(faces[0]["embedding"])
        if hit.get("person_id"):
            _profile_store().log_event(hit["person_id"], "face", hit["sim"],
                                      bool(hit.get("matched")))
        return {"ok": True, "faces": len(faces), "note": note,
                "det_score": round(faces[0]["det_score"], 3), **hit}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/face-status")
def api_face_status(warm: int = 0):
    """人脸模型状态；warm=1 就在后台把模型加载起来（第一次要十几秒）。"""
    try:
        from profiles.store import face_status, get_face_detector

        st = face_status()
        if warm and not st.get("ready") and not st.get("loading"):
            threading.Thread(target=get_face_detector, daemon=True).start()
            st = dict(st, loading=True)
        return {"ok": True, **st}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.delete("/api/profiles/{pid}/samples/{sid}")
def api_profile_del_sample(pid: int, sid: int, kind: str = "voice"):
    ok = _profile_store().delete_sample(kind, sid)
    return {"ok": ok}


@app.post("/api/profiles/{pid}/test")
def api_profile_test(pid: int, p: SamplePayload):
    """用一段录音测：是不是这个人（也给注册查重用）。"""
    try:
        from profiles.store import embed_audio

        store = _profile_store()
        if not store.get(pid):
            return {"ok": False, "error": "没有这个人"}
        audio = _pcm16_from_b64(p.pcm_b64, p.sample_rate)
        emb = embed_audio(audio)
        if emb is None:
            return {"ok": False, "error": "提取声纹失败（声纹模型没加载起来）"}
        threshold = 0.45
        sim_self = store.best_similarity_to(pid, emb)
        hit = store.match_voice(emb)
        is_this_person = sim_self >= threshold
        if is_this_person:
            store.log_event(pid, "voice", sim_self, True)
        return {"ok": True,
                "is_this_person": is_this_person,
                "similarity_to_person": sim_self,
                "threshold": threshold,
                "best_match": hit}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles/check")
def api_profile_check(p: SamplePayload):
    """注册前查重：这段声音最像谁（≥0.65 就该拦下来问一句）。"""
    try:
        from profiles.store import embed_audio

        audio = _pcm16_from_b64(p.pcm_b64, p.sample_rate)
        emb = embed_audio(audio)
        if emb is None:
            return {"ok": False, "error": "提取声纹失败"}
        hit = _profile_store().match_voice(emb, min_sim=0.65)
        return {"ok": True, "duplicate": bool(hit.get("person_id")), **hit}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles-export.csv")
def api_profiles_export_csv():
    """导出人员管理表。带 BOM，Excel 打开不乱码。"""
    try:
        csv_text = _profile_store().export_csv()
        body = "\ufeff" + csv_text
        return Response(
            content=body.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     'attachment; filename="people-manage.csv"'})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles-import.csv")
def api_profiles_import_csv(p: CsvPayload):
    """导入管理表：改备注/关系/别名、批量导声纹 wav、导入照片。"""
    try:
        if not (p.csv_text or "").strip():
            return {"ok": False, "error": "没收到 CSV 内容"}
        return {"ok": True, **(_profile_store().import_csv(p.csv_text))}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles-export.zip")
def api_profiles_export_zip(pid: int | None = None):
    """导出档案包 zip：zip 内只含 manifest.json + data/profiles/<id>/...。

    走内存流，不落 data/；不含 events 历史识别记录与档案目录外文件。
    """
    try:
        store = _profile_store()
        ids = None
        if pid is not None:
            if not store.get(pid):
                return JSONResponse(
                    {"ok": False, "error": f"没有这个档案（id={pid}）"}, 404)
            ids = [pid]
        data = store.export_zip(ids=ids)
        from urllib.parse import quote

        stamp = time.strftime("%Y%m%d-%H%M%S")
        ascii_name = f"profiles-{stamp}.zip"
        cn_name = quote(f"人物档案-{stamp}.zip", safe="")
        headers = {
            "Content-Disposition":
                f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{cn_name}",
            "Cache-Control": "no-store",
        }
        return Response(content=data, media_type="application/zip", headers=headers)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, 400)
    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": f"导出失败：{type(e).__name__}: {e}"}, 500)


@app.post("/api/profiles-import.zip")
def api_profiles_import_zip(p: ZipPayload):
    """导入档案包 zip（base64 JSON，支持 dataURL 前缀）：只新建档案，不覆盖既有档案。"""
    try:
        import base64

        s = (p.zip_b64 or "").strip()
        if not s:
            return JSONResponse({"ok": False, "error": "没收到 zip 文件内容"}, 400)
        if s.lower().startswith("data:"):
            if "," not in s:
                return JSONResponse(
                    {"ok": False, "error": "zip 内容不是合法的 base64"}, 400)
            s = s.split(",", 1)[1]
        try:
            raw = base64.b64decode("".join(s.split()), validate=True)
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "zip 内容不是合法的 base64"}, 400)
        if not raw:
            return JSONResponse({"ok": False, "error": "zip 文件是空的"}, 400)
        res = _profile_store().import_zip(raw)
        return {"ok": True, **res}
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, 400)
    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": f"导入失败：{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles-voice-options")
def api_profiles_voice_options():
    """档案详情「播报音色」候选：每次现读当前播报引擎 + 该引擎音色，不写死清单。"""
    try:
        launcher = cs.load_launcher()
        tts = launcher.get("tts") or {}
        engine = str(tts.get("engine") or "").strip()
        if not engine:
            engine = str(cs.default_tts_engine() or "").strip()
        reg = cs.load_tts_registry()
        engines = reg.get("engines") or {}
        eng = engines.get(engine) or {}
        voices = cs.list_engine_voices(engine) if engine else []
        engine_name = str(eng.get("label") or engine or "未配置")
        available = bool(engine and eng and voices)
        note = ""
        if not available:
            if not engine:
                note = "当前还没配置播报引擎（当前引擎播不了任何音色）。"
                engine_name = "未配置"
            elif not eng:
                note = f"当前播报引擎 {engine} 不在 config/tts_voices.json 里（当前引擎播不了）。"
            else:
                note = f"当前播报引擎「{engine_name}」没有可选音色（当前引擎播不了）。"
        default_voice = ""
        if eng:
            try:
                default_voice = cs._engine_default_voice(engine, reg)
            except Exception:
                default_voice = str(eng.get("voice") or "")
        return {
            "ok": True,
            "engine": engine,
            "engine_name": engine_name,
            "engine_available": available,
            "engine_note": note,
            "default_voice": default_voice,
            "voices": voices,
            "voices_by_engine": ({engine: voices} if engine else {}),
            "source": "config/launcher.json → tts.engine + config/tts_voices.json",
        }
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles-health")
def api_profiles_health():
    try:
        return {"ok": True, **(_profile_store().health())}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/profiles-events")
def api_profiles_events(limit: int = 30):
    try:
        return {"ok": True, "events": _profile_store().recent_events(limit)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


# ============================================================
# 朗读文稿（录声纹时照着念，避免每次都念同一句话）
# ============================================================

_SCRIPT_CACHE: dict = {"mtime": 0.0, "data": None}


def _read_scripts_lib() -> dict:
    """读 config/read_scripts.json；按修改时间热加载，改完不用重启。"""
    import json as _json

    p = ROOT / "config" / "read_scripts.json"
    try:
        m = p.stat().st_mtime
    except OSError:
        return {"cats": [], "items": [], "rate": {},
                "note": "缺少 config/read_scripts.json"}
    if _SCRIPT_CACHE["data"] is None or _SCRIPT_CACHE["mtime"] != m:
        _SCRIPT_CACHE["data"] = _json.loads(p.read_text(encoding="utf-8"))
        _SCRIPT_CACHE["mtime"] = m
    return _SCRIPT_CACHE["data"]


def _script_items(cat: str = "", lang: str = ""):
    """给每条文稿补上：语言、类目中文名、字数/词数、预估秒数（按每秒字数/词数算，不是实测）。"""
    lib = _read_scripts_lib()
    cats = lib.get("cats") or []
    names = {c["id"]: c.get("name", c["id"]) for c in cats}
    cat_lang = {c["id"]: (c.get("lang") or "zh") for c in cats}
    rate = lib.get("rate") or {}
    out = []
    for it in lib.get("items") or []:
        cid = it.get("cat")
        if cat and cid != cat:
            continue
        lg = cat_lang.get(cid, "zh")
        if lang and lg != lang:
            continue
        text = it.get("text") or ""
        if lg == "en":                       # 英文按词数算，中文按字数算
            n, unit = len(text.split()), "词"
        else:
            n = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
            unit = "字"
        r = float(rate.get(cid) or (2.6 if lg == "en" else 4.2))
        out.append({**it, "lang": lg, "cat_name": names.get(cid, ""),
                    "chars": n, "unit": unit, "rate": r, "sec": round(n / r, 1)})
    return cats, out


@app.get("/api/read-scripts")
def api_read_scripts(cat: str = "", lang: str = ""):
    try:
        cats, items = _script_items(cat, lang)
        lib = _read_scripts_lib()
        return {"ok": True, "langs": lib.get("langs") or [{"id": "zh", "name": "中文"}],
                "cats": cats, "items": items,
                "combo_note": lib.get("combo_note", ""),
                "note": lib.get("note", ""),
                "source": "config/read_scripts.json"}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/read-scripts-combo")
def api_read_scripts_combo(lang: str = "zh"):
    """配三段：诗文 + 散文/日常 + 绕口令（按语言各有一套分组）。"""
    import random

    try:
        lib = _read_scripts_lib()
        _, items = _script_items("", lang)
        gm = lib.get("combo_groups") or {}
        if isinstance(gm, dict):
            groups = gm.get(lang) or gm.get("zh") or []
        else:                                  # 兼容旧格式（纯列表）
            groups = gm
        if not groups:
            groups = [["poem", "ci", "classic"], ["modern", "daily"], ["tongue"]]
        picked: list[dict] = []
        used: set[str] = set()
        for g in groups:
            pool = [it for it in items if it.get("cat") in g and it["id"] not in used]
            if not pool:
                pool = [it for it in items if it["id"] not in used]
            if not pool:
                break
            it = random.choice(pool)
            picked.append(it)
            used.add(it["id"])
        return {"ok": True, "lang": lang, "items": picked,
                "combo_note": lib.get("combo_note", "")}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.get("/api/logs")
def api_logs():
    def gen():
        buf = list(_logs[-200:])
        for line in buf:
            yield f"data: {line}\n\n"
        while True:
            try:
                line = _log_q.get(timeout=10)
                yield f"data: {line}\n\n"
            except queue.Empty:
                yield ": ping\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/health")
def api_health():
    return {"ok": True, "running": _running()}

@app.post("/api/estimate")
def api_estimate(p: SavePayload):
    """按"还没保存的表单"实时估算资源占用。"""
    try:
        st = cs.current_state()
        payload = p.model_dump(exclude_none=True)
        llm = payload.get("llm") or st["launcher"].get("llm", {})
        services = payload.get("services") or st["launcher"].get("services", {})
        # 外部 API 模式下本机模型不启动 —— 估算里必须记 0，别把 2.5 GB 算进预算
        if str((llm or {}).get("backend") or "").strip().lower() in (
                "openai", "api", "external"):
            services = dict(services)
            services["llm"] = False
        cvp = payload.get("cv") or {}
        asrp = payload.get("asr") or {}
        cfg = {
            "services": services,
            "llm": {**llm, "model_path": str(cs.LLAMACPP / (llm.get("model") or ""))},
            "cv": {"face": ((payload.get("models") or {}).get("face")
                            or st["models"]["face"]),
                   "affect": cvp.get("affect", st["toggles"]["affect"]),
                   "affect_device": cvp.get("affect_device",
                                            st["toggles"]["affect_device"]),
                   "yolo": cvp.get("yolo", st["toggles"]["yolo"])},
            "asr": {"ser": asrp.get("ser", st["toggles"]["ser"]),
                    "speaker": asrp.get("speaker", st["toggles"]["speaker"])},
        }
        return {"ok": True, "resource": est.estimate(cfg, {})}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


# ============================================================
#  人脸引导录制的角度表（config/face_guide.json 可改，页面也能改）
# ============================================================

# 默认九项：正面 + 上下左右 + 四个斜角。required=True 的那项没拍到不让保存。
FACE_GUIDE_DEFAULT: list[dict] = [
    {"key": "front", "label": "正面", "arrow": "●", "required": True, "sec": 3,
     "tip": "正对镜头，眼睛看镜头，别歪头"},
    {"key": "up", "label": "抬头", "arrow": "↑", "required": False, "sec": 3,
     "tip": "下巴微抬一点，让镜头看到眉骨"},
    {"key": "down", "label": "低头", "arrow": "↓", "required": False, "sec": 3,
     "tip": "下巴微收，让镜头看到发际线"},
    {"key": "left", "label": "左转", "arrow": "←", "required": False, "sec": 3,
     "tip": "头慢慢转向你的左边，大约 45 度"},
    {"key": "right", "label": "右转", "arrow": "→", "required": False, "sec": 3,
     "tip": "头慢慢转向你的右边，大约 45 度"},
    {"key": "upleft", "label": "左上", "arrow": "↖", "required": False, "sec": 3,
     "tip": "往左上方抬 30 度左右"},
    {"key": "upright", "label": "右上", "arrow": "↗", "required": False, "sec": 3,
     "tip": "往右上方抬 30 度左右"},
    {"key": "downleft", "label": "左下", "arrow": "↙", "required": False, "sec": 3,
     "tip": "往左下方低 30 度左右"},
    {"key": "downright", "label": "右下", "arrow": "↘", "required": False, "sec": 3,
     "tip": "往右下方低 30 度左右"},
]


def _guide_path() -> Path:
    return ROOT / "config" / "face_guide.json"


def _clean_guide(raw) -> list[dict]:
    """把外面给的角度表收拾干净：去空项、限长、至少留一项必拍。"""
    out: list[dict] = []
    for i, it in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(it, dict):
            continue
        label = str(it.get("label") or "").strip()[:24]
        if not label:
            continue
        key = str(it.get("key") or "").strip()
        if not key or not all(c.isalnum() or c in "_-" for c in key):
            key = f"c{i + 1}"
        try:
            sec = float(it.get("sec") or 3)
        except (TypeError, ValueError):
            sec = 3.0
        out.append({
            "key": key[:24],
            "label": label,
            "arrow": str(it.get("arrow") or "")[:2],
            "tip": str(it.get("tip") or "").strip()[:60],
            "required": bool(it.get("required")),
            "sec": max(2.0, min(8.0, sec)),
        })
        if len(out) >= 16:
            break
    if not out:
        out = [dict(x) for x in FACE_GUIDE_DEFAULT]
    if not any(x["required"] for x in out):
        out[0]["required"] = True
    return out


def _load_guide() -> list[dict]:
    """读 config/face_guide.json；没有或坏了就用默认九项。"""
    import json as _json

    p = _guide_path()
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [dict(x) for x in FACE_GUIDE_DEFAULT]
    items = data.get("items") if isinstance(data, dict) else data
    return _clean_guide(items)


@app.get("/api/face-guide")
def api_face_guide_get():
    """人脸引导录制的角度表：当前表 + 出厂默认（页面用它做「恢复默认」）。"""
    try:
        return {"ok": True, "items": _load_guide(),
                "defaults": [dict(x) for x in FACE_GUIDE_DEFAULT],
                "source": "config/face_guide.json"}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)


@app.post("/api/face-guide")
def api_face_guide_save(p: FaceGuidePayload):
    """保存自定义角度/部位表（自己加「戴眼镜正面」这种项）。"""
    import json as _json

    try:
        items = _clean_guide([m.model_dump() for m in p.items])
        path = _guide_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_bytes(
            (_json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n")
            .encode("utf-8"))
        os.replace(tmp, path)
        return {"ok": True, "items": items, "source": "config/face_guide.json"}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
