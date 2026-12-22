#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
WebUI —— Controller 的统一监控面板（HTML 外置版）

- Python 只负责路由和 SSE 转发
- HTML/CSS/JS 全部放在同目录的 webui.html
- ASR / CV 的 HTTP 请求通过本模块代理转发到上游服务
- 上游地址从 controller_cfg 的 events URL 派生（支持 --cv-url / --asr-url）
"""
from __future__ import annotations

import asyncio
import json
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

# 项目根加入模块搜索路径（attach 包在项目根，与 Controller/ 同级）
_ROOT_DIR = Path(__file__).resolve().parent.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

import attach
from attach.manager import AttachError, AttachManager
from attach.speaker_bridge import SpeakerBridge
from virtualio import VirtualIO

try:
    from attach.wireless import WirelessError, WirelessManager
except Exception as _wireless_import_err:  # pragma: no cover
    WirelessManager = None

    class WirelessError(RuntimeError):
        pass

    print(f"[WebUI] 无线接入模块加载失败: "
          f"{type(_wireless_import_err).__name__}: {_wireless_import_err}")

try:
    from attach import qrscan
except Exception as _qrscan_import_err:  # pragma: no cover
    qrscan = None
    print(f"[WebUI] 扫码模块加载失败: "
          f"{type(_qrscan_import_err).__name__}: {_qrscan_import_err}")


# 默认上游地址（当 controller_cfg 未提供或解析失败时使用）
DEFAULT_CV_BASE  = "http://127.0.0.1:8100"
DEFAULT_ASR_BASE = "http://127.0.0.1:8201"

WEBUI_HTML = Path(__file__).resolve().parent / "webui.html"


# CV 快照 kind → 上游路径
CV_SNAPSHOT_PATHS = {
    "raw":      "/snapshot",
    "pose":     "/snapshot/pose",
    "skeleton": "/snapshot/skeleton",
    "objects":  "/snapshot/objects",
    "faces":    "/snapshot/faces",
    "hands":    "/snapshot/hands",
}


# ============================================================
# URL 派生工具
# ============================================================

def _derive_base(events_url: Optional[str], default_base: str) -> str:
    """从 SSE 事件 URL 派生 base URL。

    例：
        'http://127.0.0.1:8100/events'   → 'http://127.0.0.1:8100'
        'http://192.168.1.5:8100/events' → 'http://192.168.1.5:8100'
        'http://127.0.0.1:8100'          → 'http://127.0.0.1:8100'
        '' 或 None 或解析失败            → 返回 default_base
    """
    if not events_url:
        return default_base
    try:
        p = urlparse(events_url)
        if p.scheme and p.netloc:
            return f"{p.scheme}://{p.netloc}"
    except Exception:
        pass
    return default_base


def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _turns_messages(items) -> tuple[int, int]:
    """历史条目 → (轮数, 条数)。

    历史是按"用户一条 / 助手一条"交替存的，条数一般是轮数的两倍。
    以前直接把条数当轮数报给界面：连问三句会显示「上下文 6 轮」，
    自己一眼就能看出不对（2026-12-06 复查时抓到）。
    """
    n = len(items or [])
    return ((n + 1) // 2, n)


# ============================================================
# 事件广播器
# ============================================================

class EventBroadcaster:
    """线程安全的 SSE 广播器"""

    def __init__(self, queue_size: int = 512):
        self._subscribers: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._queue_size = queue_size
        self._total_events = 0
        self._start_ts = time.time()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=self._queue_size)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def broadcast(self, event_type: str, event: dict):
        self._total_events += 1
        payload = dict(event)
        payload["_event_type"] = event_type
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @property
    def total_events(self) -> int:
        return self._total_events

    @property
    def uptime(self) -> float:
        return time.time() - self._start_ts


# ============================================================
# HTML 读取
# ============================================================

def _load_html() -> str:
    try:
        return WEBUI_HTML.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (
            "<!DOCTYPE html><html><body style='font-family:sans-serif;padding:40px'>"
            f"<h1>WebUI HTML 文件缺失</h1>"
            f"<p>请确认文件存在: <code>{WEBUI_HTML}</code></p>"
            "</body></html>"
        )
    except Exception as e:
        return (
            f"<!DOCTYPE html><html><body style='font-family:sans-serif;padding:40px'>"
            f"<h1>读取 HTML 失败</h1><pre>{type(e).__name__}: {e}</pre>"
            "</body></html>"
        )


# ============================================================
# 本机回环小接口的防护（/api/speak /api/notice /api/notices）
# ============================================================

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _client_host(request) -> str:
    client = getattr(request, "client", None)
    if client is None:
        return ""
    host = getattr(client, "host", None)
    if host is None and isinstance(client, (tuple, list)) and client:
        host = client[0]
    return str(host or "").strip().lower()


def _is_loopback(request) -> bool:
    return _client_host(request) in _LOOPBACK_HOSTS


def _origin_allowed(request, controller_cfg=None) -> bool:
    """带 Origin 时只放行同端口的 127.0.0.1 / localhost / [::1]。"""
    origin = request.headers.get("origin")
    if not origin:
        return True
    ports = set()
    if controller_cfg is not None:
        try:
            p_cfg = int(getattr(controller_cfg, "webui_port", 0) or 0)
            if p_cfg:
                ports.add(p_cfg)
        except Exception:
            pass
    try:
        if request.url.port:
            ports.add(int(request.url.port))
    except Exception:
        pass
    host_hdr = (request.headers.get("host") or "").strip()
    if host_hdr:
        try:
            p = urlparse("//" + host_hdr).port
            if p:
                ports.add(int(p))
        except Exception:
            pass
    if not ports:
        ports.add(8095)
    allowed = set()
    for p in ports:
        allowed.add(f"http://127.0.0.1:{p}")
        allowed.add(f"http://localhost:{p}")
        allowed.add(f"http://[::1]:{p}")
    return origin.strip().lower() in allowed


def _platform_name() -> str:
    """sys.platform → 助手对外声明的平台名（windows / macos / linux）。"""
    p = sys.platform or ""
    if p.startswith("win"):
        return "windows"
    if p == "darwin":
        return "macos"
    return "linux"


# ============================================================
# FastAPI 应用
# ============================================================

def create_app(broadcaster: EventBroadcaster,
               controller_cfg=None,
               on_user_text=None,
               on_history=None,
               on_clear_history=None,
               on_speak=None,
               on_notice=None,
               on_notices=None) -> FastAPI:
    # ---- 从 controller_cfg 派生上游 base URL ----
    cv_events_url  = getattr(controller_cfg, "cv_events_url",  "") if controller_cfg else ""
    asr_events_url = getattr(controller_cfg, "asr_events_url", "") if controller_cfg else ""

    cv_base  = _derive_base(cv_events_url,  DEFAULT_CV_BASE)
    asr_base = _derive_base(asr_events_url, DEFAULT_ASR_BASE)

    print(f"{_ts()} [WebUI] CV  base: {cv_base}")
    print(f"{_ts()} [WebUI] ASR base: {asr_base}")

    app = FastAPI(title="Controller WebUI", docs_url=None, redoc_url=None)

    # 手机接入（USB）管理器：app 生命周期共用一份（线程安全）
    attach_mgr = AttachManager()
    app.state.attach_manager = attach_mgr

    # 第二层：系统级虚拟摄像头（OBS Virtual Camera）
    try:
        _virtual_port = int(getattr(controller_cfg, "webui_port", 0) or 0)
    except Exception:
        _virtual_port = 0
    if _virtual_port <= 0:
        _virtual_port = 8095
    virtualio = VirtualIO(attach_mgr, _virtual_port)
    app.state.virtualio = virtualio

    # 手机扬声器（电脑声音 → 手机）：复用 attach 的 adb forward 通道
    speaker = SpeakerBridge(attach_mgr)
    app.state.speaker = speaker

    # 无线接入（同一 Wi-Fi · 蜂群）：USB 优先，无线回退
    wireless = None
    if WirelessManager is not None:
        try:
            wireless = WirelessManager()
            app.state.wireless = wireless
        except Exception as _e:
            app.state.wireless = None
            print(f"{_ts()} [WebUI] 初始化无线接入失败: "
                  f"{type(_e).__name__}: {_e}")
    else:
        app.state.wireless = None

    # --------------------------------------------------------
    # 首页 + 健康检查 + 前端配置
    # --------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def index():
        return _load_html()

    @app.get("/health")
    def health():
        return {
            "ok": True,
            "subscribers": broadcaster.subscriber_count,
            "total_events": broadcaster.total_events,
            "uptime": round(broadcaster.uptime, 1),
            "cv_base": cv_base,
            "asr_base": asr_base,
        }

    @app.get("/api/config")
    def get_config():
        if controller_cfg is None:
            return {"enable_cv": True, "enable_asr": True}
        return {
            "enable_cv": bool(getattr(controller_cfg, "enable_cv", True)),
            "enable_asr": bool(getattr(controller_cfg, "enable_asr", True)),
            "vision_mode": bool(getattr(controller_cfg, "llm_vision_mode", False)),
            "llm_model": str(getattr(controller_cfg, "llm_model", "")),
        }

    # --------------------------------------------------------
    # 打字输入（文字 + 预构建 prompt 一起送 LLM）
    # --------------------------------------------------------

    @app.post("/api/chat")
    def chat_input(payload: dict):
        text = (payload or {}).get("text", "")
        text = str(text).strip()
        if not text:
            return {"ok": False, "error": "输入为空"}
        if on_user_text is None:
            return {"ok": False, "error": "Controller 未接入"}
        try:
            return on_user_text(text)
        except Exception as e:
            print(f"{_ts()} [WebUI] /api/chat 异常: {type(e).__name__}: {e}")
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    @app.get("/api/history")
    def history_info():
        """当前上下文里存了多少轮（"新开对话"之前可以先看一眼）。"""
        try:
            items = on_history() if on_history else []
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        items = items or []
        turns, messages = _turns_messages(items)
        return {"ok": True, "turns": turns, "messages": messages, "items": items}

    @app.post("/api/chat/clear")
    def chat_clear():
        """开始新对话：清空上下文历史，后续提问不再带旧内容。"""
        n = 0
        try:
            n = len(on_history() or []) if on_history else 0
            if on_clear_history is None:
                return {"ok": False, "error": "Controller 没接上清空能力"}
            on_clear_history()
        except Exception as e:
            print(f"{_ts()} [WebUI] 清空上下文失败: {type(e).__name__}: {e}")
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        turns = (n + 1) // 2
        print(f"{_ts()} [WebUI] 已清空上下文（{turns} 轮 / {n} 条历史）")
        return {"ok": True, "cleared": turns, "cleared_messages": n}

    @app.get("/api/llm/caps")
    def llm_caps():
        """把 Controller 探测到的模型能力透给前端（模型名 / 是否视觉）。"""
        caps = getattr(on_user_text, "__self__", None)
        caps = getattr(caps, "llm_caps", None) if caps is not None else None
        return caps or {}

    # --------------------------------------------------------
    # 陌生人播报 / 提醒（只对本机回环开放）
    # --------------------------------------------------------

    def _local_guard(request):
        if not _is_loopback(request):
            return JSONResponse(status_code=403,
                                content={"ok": False, "error": "只允许本机访问"})
        if not _origin_allowed(request, controller_cfg):
            return JSONResponse(status_code=403,
                                content={"ok": False, "error": "跨源请求被拒绝"})
        return None

    async def _read_json_object(request):
        try:
            payload = await request.json()
        except Exception:
            return None, JSONResponse(status_code=400,
                                      content={"ok": False, "error": "请求体不是合法 JSON"})
        if not isinstance(payload, dict):
            return None, JSONResponse(status_code=400,
                                      content={"ok": False, "error": "请求体必须是 JSON 对象"})
        return payload, None

    def _attach_connected() -> bool:
        """手机麦克风/摄像头是否已接入（USB 或无线）。"""
        try:
            if attach_mgr.is_connected():
                return True
        except Exception:
            pass
        return bool(wireless is not None and wireless.is_connected())

    def _attach_camera_jpeg():
        """USB 优先；USB 已连但失败不回退无线；否则走无线；都没有给中文错。"""
        try:
            usb_on = bool(attach_mgr.is_connected())
        except Exception:
            usb_on = False
        if usb_on:
            return attach_mgr.fetch_camera_jpeg()
        if wireless is not None and wireless.is_connected():
            return wireless.fetch_camera_jpeg()
        return None, "手机摄像头未接入（USB / 无线）"

    def _jpeg_response(data: bytes) -> Response:
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )

    def _pcm_response(manager, label: str):
        cursor = manager.create_mic_cursor()
        if cursor is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": f"手机麦克风未接入（{label}）"},
            )

        def gen():
            try:
                for chunk in manager.iter_mic(cursor):
                    yield chunk
            except GeneratorExit:
                raise
            finally:
                manager.close_mic_cursor(cursor)

        return StreamingResponse(
            gen(),
            media_type="application/octet-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Audio-Format": "pcm-s16le-16000-mono",
            },
        )

    def _read_text_field(payload):
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return None, JSONResponse(status_code=400,
                                      content={"ok": False, "error": "text 不能为空"})
        text = text.strip()
        if len(text) > 200:
            return None, JSONResponse(status_code=400,
                                      content={"ok": False, "error": "text 不能超过 200 字"})
        source = payload.get("source")
        source = str(source).strip()[:64] if source is not None else ""
        return (text, source), None

    @app.post("/api/speak")
    async def api_speak(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        payload, err = await _read_json_object(request)
        if err is not None:
            return err
        parsed, err = _read_text_field(payload)
        if err is not None:
            return err
        text, source = parsed
        if on_speak is None:
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": "Controller 未接入"})
        try:
            result = on_speak(text, source)
        except Exception as e:
            return JSONResponse(status_code=500,
                                content={"ok": False, "error": f"{type(e).__name__}: {e}"})
        if not isinstance(result, dict):
            return JSONResponse(status_code=500,
                                content={"ok": False, "error": "语音接口返回格式不对"})
        if result.get("ok") is True:
            try:
                n = int(result.get("sentences") or 0)
            except Exception:
                n = 0
            return {"ok": True, "sentences": n}
        if result.get("busy") is True:
            return JSONResponse(status_code=409,
                                content={"ok": False, "busy": True})
        return JSONResponse(status_code=503,
                            content={"ok": False,
                                     "error": str(result.get("error") or "语音不可用")})

    @app.post("/api/notice")
    async def api_notice(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        payload, err = await _read_json_object(request)
        if err is not None:
            return err
        parsed, err = _read_text_field(payload)
        if err is not None:
            return err
        text, source = parsed
        if on_notice is None:
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": "Controller 未接入"})
        try:
            result = on_notice(text, source)
        except Exception as e:
            return JSONResponse(status_code=500,
                                content={"ok": False, "error": f"{type(e).__name__}: {e}"})
        if isinstance(result, dict) and result.get("ok") is True:
            try:
                nid = int(result.get("id") or 0)
            except Exception:
                nid = 0
            return {"ok": True, "id": nid}
        error = result.get("error") if isinstance(result, dict) else ""
        return JSONResponse(status_code=503,
                            content={"ok": False, "error": str(error or "提醒没存上")})

    @app.get("/api/notices")
    def api_notices(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        raw_after = request.query_params.get("after")
        after_val = None
        if raw_after is not None:
            try:
                n = int(str(raw_after).strip())
                if n >= 0:
                    after_val = n
            except Exception:
                after_val = None
        if on_notices is None:
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": "Controller 未接入"})
        try:
            result = on_notices(after_val)
        except Exception as e:
            return JSONResponse(status_code=500,
                                content={"ok": False, "error": f"{type(e).__name__}: {e}"})
        result = result if isinstance(result, dict) else {}
        try:
            latest = int(result.get("latest_id") or 0)
        except Exception:
            latest = 0
        notices = result.get("notices") if isinstance(result.get("notices"), list) else []
        if after_val is None:
            notices = []
        return {"ok": True, "latest_id": latest, "notices": notices}

    # --------------------------------------------------------
    # 推流测试探测（只回环）：MU 用来确认电脑端助手在线
    # --------------------------------------------------------

    @app.get("/api/streamtest/ping")
    def streamtest_ping(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        return {
            "ok": True,
            "app": "assistant",
            "name": "Windows 家庭助手",
            "version": attach.__version__,
            "platform": _platform_name(),
        }

    # --------------------------------------------------------
    # 第二层：虚拟摄像头（只回环）
    # camera.html 给 OBS 浏览器源用，不设 _local_guard（同源 img 请求无 Origin）
    # --------------------------------------------------------

    @app.get("/api/virtual/status")
    def virtual_status(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            return virtualio.status()
        except Exception as e:
            return JSONResponse(
                status_code=500,
                content={"ok": False,
                         "error": f"读取虚拟摄像头状态失败：{type(e).__name__}"},
            )

    @app.post("/api/virtual/camera/start")
    def virtual_camera_start(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            st = virtualio.status()
            attach = (st or {}).get("attach") or {}
            if not attach.get("connected"):
                return {"ok": False, "error": "先在上面接入手机"}
            # V-B2：等桥等到本次启动出结论（成功/失败/超时）再回响应
            res = virtualio.obs.start()
            if isinstance(res, dict):
                if res.get("ok"):
                    return {"ok": True}
                return {"ok": False,
                        "error": str(res.get("error")
                                     or "启动虚拟摄像头失败，请重试")}
            return ({"ok": True} if res
                    else {"ok": False, "error": "启动虚拟摄像头失败，请重试"})
        except Exception:
            return {"ok": False, "error": "启动虚拟摄像头失败，请稍后重试"}

    @app.post("/api/virtual/camera/stop")
    def virtual_camera_stop(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            # V-B2：等停止完成（进程退出 + 配置还原）再回响应
            res = virtualio.obs.stop()
            if isinstance(res, dict):
                if res.get("ok"):
                    return {"ok": True}
                return {"ok": False,
                        "error": str(res.get("error")
                                     or "关闭虚拟摄像头失败，请重试")}
            return ({"ok": True} if res
                    else {"ok": False, "error": "关闭虚拟摄像头失败，请重试"})
        except Exception:
            return {"ok": False, "error": "停止虚拟摄像头失败，请稍后重试"}

    @app.get("/streamtest/camera.html")
    def streamtest_camera_html():
        html = (
            "<!DOCTYPE html>\n"
            "<html lang=\"zh-CN\">\n"
            "<head>\n"
            "<meta charset=\"utf-8\">\n"
            "<title>手机摄像头</title>\n"
            "<style>\n"
            "  html,body{width:100%;height:100%;}\n"
            "  body{margin:0;background:#000;overflow:hidden;"
            "display:flex;align-items:center;justify-content:center;}\n"
            "  #cam{width:100%;height:100%;object-fit:contain;display:block;}\n"
            "  #empty{display:none;position:absolute;color:#e2e8f0;"
            "font:16px/1.6 -apple-system,'Microsoft YaHei',sans-serif;"
            "text-align:center;padding:24px;}\n"
            "</style>\n"
            "</head>\n"
            "<body>\n"
            "<img src=\"/api/attach/camera.mjpg\" "
            "style=\"width:100%;height:100%;object-fit:contain\" "
            "alt=\"手机摄像头\" "
            "onerror=\"this.style.display='none';"
            "var e=document.getElementById('empty');"
            "if(e)e.style.display='block';\">\n"
            "<div id=\"empty\">手机未接入（USB）——请在助手网页里先接入手机</div>\n"
            "</body>\n"
            "</html>"
        )
        return HTMLResponse(content=html)

    # --------------------------------------------------------
    # SSE 事件流
    # --------------------------------------------------------

    @app.get("/events")
    async def events():
        q = broadcaster.subscribe()

        async def gen():
            hello = {"_event_type": "hello", "msg": "connected"}
            yield f"data: {json.dumps(hello, ensure_ascii=False)}\n\n"
            loop = asyncio.get_event_loop()
            try:
                while True:
                    try:
                        ev = await loop.run_in_executor(
                            None, lambda: q.get(timeout=1.0)
                        )
                    except queue.Empty:
                        yield ": ping\n\n"
                        continue
                    except RuntimeError:
                        # 2026-12-04：进程正在退出时默认线程池已关闭，这里会抛
                        # "cannot schedule new futures after shutdown"。它不是故障
                        # （用户看到的就是一屏英文堆栈），安静收尾即可。
                        break
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                broadcaster.unsubscribe(q)

        return StreamingResponse(
            gen(), media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    # ========================================================
    # ASR 代理（转发到 asr_base）
    # ========================================================

    @app.get("/api/asr/devices")
    def proxy_asr_devices():
        try:
            r = requests.get(f"{asr_base}/devices", timeout=5)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e), "mics": [], "loopbacks": []}

    @app.post("/api/asr/start")
    def proxy_asr_start(payload: dict, request: Request):
        # 手机麦克风（USB / 无线接入）：未接入直接中文报错；已接入注入本机 PCM 代理地址
        if isinstance(payload, dict) and str(payload.get("source") or "") == "phone":
            if not _attach_connected():
                return {"ok": False, "error": "手机麦克风未接入（USB / 无线）"}
            port = None
            try:
                port = request.url.port
            except Exception:
                port = None
            if not port:
                try:
                    port = int(getattr(controller_cfg, "webui_port", 0) or 0)
                except Exception:
                    port = 0
            if not port:
                port = 8095
            payload = dict(payload)
            payload["phone_url"] = (
                f"http://127.0.0.1:{port}/api/attach/mic.pcm"
            )
        try:
            r = requests.post(f"{asr_base}/start", json=payload, timeout=30)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @app.post("/api/asr/stop")
    def proxy_asr_stop():
        try:
            r = requests.post(f"{asr_base}/stop", timeout=5)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @app.get("/api/asr/status")
    def proxy_asr_status():
        try:
            r = requests.get(f"{asr_base}/status", timeout=5)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ========================================================
    # 手机接入（USB）：设备/接入/断开/状态/摄像头/麦克风流（只回环）
    # ========================================================

    @app.get("/api/attach/devices")
    def attach_devices(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            attach_mgr.ensure_reverse_probe()
        except Exception:
            pass
        connected = attach_mgr.connected_summary()
        try:
            devices = attach_mgr.list_devices()
        except AttachError as e:
            return {"ok": False, "error": str(e),
                    "devices": [], "connected": connected}
        except Exception as e:
            return {"ok": False,
                    "error": f"列出 USB 设备失败：{type(e).__name__}: {e}",
                    "devices": [], "connected": connected}
        return {"ok": True, "devices": devices, "connected": connected}

    @app.post("/api/attach/connect")
    def attach_connect(payload: dict, request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if not isinstance(payload, dict):
            return {"ok": False, "error": "请求体必须是 JSON 对象"}
        serial = str(payload.get("serial") or "").strip()
        if not serial:
            return {"ok": False, "error": "缺少手机序列号（serial）"}
        try:
            attach_mgr.connect(serial)
        except AttachError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            return {"ok": False,
                    "error": f"接入失败：{type(e).__name__}: {e}"}
        return {"ok": True}

    @app.post("/api/attach/disconnect")
    def attach_disconnect(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            attach_mgr.disconnect()
        except Exception as e:
            return {"ok": False,
                    "error": f"断开失败：{type(e).__name__}: {e}"}
        return {"ok": True, "connected": False}

    # ---- 无线接入（同一 Wi-Fi · 蜂群，只回环） ----
    @app.get("/api/attach/wireless/peers")
    def attach_wireless_peers(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if wireless is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "无线接入模块不可用", "peers": []},
            )
        try:
            peers = wireless.peers()
        except Exception as e:
            msg = (str(e) if isinstance(e, WirelessError)
                   else "读取信任手机失败，请稍后再试")
            return {"ok": False, "error": msg, "peers": []}
        st = wireless.status()
        return {
            "ok": True,
            "peers": peers,
            "hive_dir": st.get("hive_dir", ""),
            "pc_node_id": st.get("pc_node_id", ""),
            "connected": bool(st.get("connected")),
            "node_id": st.get("node_id", ""),
            "error": st.get("error", ""),
        }

    @app.post("/api/attach/wireless/connect")
    async def attach_wireless_connect(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        payload, err = await _read_json_object(request)
        if err is not None:
            return err
        node_id = str(payload.get("node_id") or "").strip()
        if not node_id:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "缺少 node_id"},
            )
        if wireless is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "无线接入模块不可用"},
            )
        try:
            st = await asyncio.to_thread(wireless.connect, node_id)
        except WirelessError as e:
            return {"ok": False, "error": str(e), "status": wireless.status()}
        except Exception as e:
            return {"ok": False,
                    "error": "无线接入失败，请稍后再试",
                    "status": wireless.status()}
        return {"ok": True, "status": st}

    @app.post("/api/attach/wireless/disconnect")
    def attach_wireless_disconnect(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if wireless is None:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "无线接入模块不可用"},
            )
        try:
            wireless.disconnect()
        except Exception as e:
            return {"ok": False,
                    "error": "断开无线失败，请稍后再试"}
        return {"ok": True, "status": wireless.status()}

    @app.get("/api/attach/wireless/status")
    def attach_wireless_status(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if wireless is None:
            return {"ok": True, "connected": False, "error": "无线接入模块不可用"}
        return wireless.status()

    @app.get("/api/attach/status")
    def attach_status(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        st = attach_mgr.status()
        if not isinstance(st, dict):
            st = {"ok": True, "connected": False}
        wst = wireless.status() if wireless is not None else {"ok": True, "connected": False}
        st["mode"] = ("usb" if st.get("connected")
                      else ("wireless" if wst.get("connected") else "none"))
        st["wireless"] = wst
        return st

    @app.get("/api/attach/camera.jpg")
    def attach_camera(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if attach_mgr.is_connected():
            data, err = attach_mgr.fetch_camera_jpeg()
            if data:
                return _jpeg_response(data)
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": err or "暂无手机画面"},
            )
        if wireless is not None and wireless.is_connected():
            data, err = wireless.fetch_camera_jpeg()
            if data:
                return _jpeg_response(data)
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": err or "暂无手机画面"},
            )
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": "手机摄像头未接入（USB / 无线）"},
        )

    # 手机扫码枪（只回环）：手机拍一张 → 本机 OpenCV 解码 → 回文本
    # 复用 _attach_camera_jpeg()（USB 优先→无线→503）；不改 camera.jpg
    @app.post("/api/qr/scan")
    def qr_scan(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if qrscan is None:
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": "电脑端缺少扫码组件，扫码暂时用不了"})
        try:
            usb_on = bool(attach_mgr.is_connected())
        except Exception:
            usb_on = False
        try:
            data, err = _attach_camera_jpeg()
        except Exception:
            data, err = None, "取手机画面失败，请再试一次"
        if not data:
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": err or "暂无手机画面"})
        source = "usb" if usb_on else "wireless"
        try:
            res = qrscan.decode_image(data)
        except Exception:
            res = None
        if not isinstance(res, dict):
            res = {"ok": False, "error": "扫码解码失败，请再扫一次"}
        text = str(res.get("text") or "")
        if res.get("ok") is True and text.strip():
            return {"ok": True, "text": text,
                    "format": str(res.get("format") or "qr"),
                    "decoder": str(res.get("decoder") or "qrcode"),
                    "source": source}
        return {"ok": False,
                "error": str(res.get("error") or "没识别到二维码或条形码：把码放正、离近一点、光线亮一点")}

    @app.post("/api/screen/show")
    async def screen_show(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        payload, err = await _read_json_object(request)
        if err is not None:
            return err
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return JSONResponse(status_code=400,
                                content={"ok": False, "error": "提示内容不能为空"})
        text = text.strip()
        if len(text) > 200:
            return JSONResponse(status_code=400,
                                content={"ok": False, "error": "提示内容最多 200 个字"})
        raw_sec = payload.get("duration_sec", 30)
        if (isinstance(raw_sec, bool) or not isinstance(raw_sec, int)
                or raw_sec < 1 or raw_sec > 600):
            return JSONResponse(status_code=400,
                                content={"ok": False, "error": "显示时长只能是 1–600 秒的整数"})
        if wireless is None or not wireless.is_connected():
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": "手机未接入（无线），提示屏走无线蜂群"})
        try:
            res = await asyncio.to_thread(wireless.show_screen, text, raw_sec * 1000)
        except Exception:
            return JSONResponse(status_code=503,
                                content={"ok": False, "error": "发送提示屏失败，请稍后再试"})
        if isinstance(res, dict) and res.get("ok") is True:
            return {"ok": True,
                    "duration_ms": int(res.get("duration_ms") or raw_sec * 1000),
                    "text": text}
        kind = str((res or {}).get("kind") or "") if isinstance(res, dict) else ""
        msg = str((res or {}).get("error") or "") if isinstance(res, dict) else ""
        if kind in ("not_connected", "transport") or not msg:
            return JSONResponse(status_code=503,
                                content={"ok": False,
                                         "error": msg or "发送提示屏失败，请稍后再试"})
        return {"ok": False, "error": msg}

    @app.get("/api/attach/mic.pcm")
    def attach_mic_pcm(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if attach_mgr.is_connected():
            return _pcm_response(attach_mgr, "USB")
        if wireless is not None and wireless.is_connected():
            wst = wireless.status()
            if not wireless.mic_ready():
                err = (wst.get("mic_error") or wst.get("error")
                       or "手机麦克风当前不可用（请检查手机授权或蜂群是否开着）")
                return JSONResponse(
                    status_code=503,
                    content={"ok": False, "error": str(err)},
                )
            return _pcm_response(wireless, "无线")
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": "手机麦克风未接入（USB / 无线）"},
        )
    @app.get("/api/attach/camera.mjpg")
    def attach_camera_mjpg(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        if attach_mgr.is_connected():
            fetch = attach_mgr.fetch_camera_jpeg
            wireless_mode = False
        elif wireless is not None and wireless.is_connected():
            fetch = wireless.fetch_camera_jpeg
            wireless_mode = True
        else:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": "手机摄像头未接入（USB / 无线）"},
            )
        first, err = fetch()
        if not first:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "error": err or "暂无手机画面"},
            )

        def gen():
            def frame(data: bytes) -> bytes:
                return (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(data)).encode("ascii")
                    + b"\r\n\r\n" + data + b"\r\n"
                )

            yield frame(first)
            if wireless_mode:
                # 无线：约 4 fps（每帧一次 camera.snapshot），连续 3 次失败跳出。
                fails = 0
                while True:
                    time.sleep(0.2)
                    data, _err = fetch()
                    if data:
                        fails = 0
                        yield frame(data)
                    else:
                        fails += 1
                        if fails >= 3:
                            break
            else:
                while True:
                    data, _err = fetch()
                    if data:
                        yield frame(data)
                    else:
                        time.sleep(0.2)

        return StreamingResponse(
            gen(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
            },
        )

    # --------------------------------------------------------
    # 手机扬声器（电脑声音 → 手机，只回环）
    # --------------------------------------------------------

    @app.get("/api/speaker/status")
    def speaker_status(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            return speaker.status()
        except Exception as e:
            return JSONResponse(
                status_code=500,
                content={"ok": False,
                         "running": False, "attach_connected": False,
                         "sent_bytes": 0, "last_sent_at": 0.0, "peak": 0.0,
                         "error": f"读取手机扬声器状态失败：{type(e).__name__}"},
            )

    @app.post("/api/speaker/start")
    def speaker_start(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            return speaker.start()
        except Exception as e:
            return {"ok": False,
                    "error": f"启动手机扬声器失败：{type(e).__name__}"}

    @app.post("/api/speaker/stop")
    def speaker_stop(request: Request):
        blocked = _local_guard(request)
        if blocked is not None:
            return blocked
        try:
            return speaker.stop()
        except Exception as e:
            return {"ok": False,
                    "error": f"停止手机扬声器失败：{type(e).__name__}"}

    # ========================================================
    # CV 快照代理（转发到 cv_base）
    # ========================================================

    @app.get("/api/cv/snapshot/{kind}")
    def proxy_cv_snapshot(kind: str):
        if kind not in CV_SNAPSHOT_PATHS:
            return Response(status_code=400, content=b"unknown kind")
        # 只有 raw 走手机摄像头（USB 优先、无线回退）；失败回退原 CV 代理。
        # pose / skeleton / objects / faces / hands 仍是本机 CV。
        if kind == "raw" and _attach_connected():
            data, _err = _attach_camera_jpeg()
            if data:
                return Response(
                    content=data,
                    media_type="image/jpeg",
                    headers={
                        "Cache-Control": "no-cache, no-store, must-revalidate",
                        "Pragma": "no-cache",
                        "Expires": "0",
                    },
                )
        try:
            r = requests.get(
                f"{cv_base}{CV_SNAPSHOT_PATHS[kind]}",
                timeout=5,
            )
            if r.status_code != 200:
                return Response(status_code=r.status_code,
                                content=b"upstream error")
            return Response(
                content=r.content,
                media_type="image/jpeg",
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )
        except Exception:
            return Response(status_code=503, content=b"CV not available")

    # ========================================================
    # CV YOLO 控制代理（转发到 cv_base）
    # ========================================================

    @app.post("/api/cv/yolo/start")
    def proxy_cv_yolo_start():
        try:
            r = requests.post(f"{cv_base}/yolo/start", timeout=30)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @app.post("/api/cv/yolo/stop")
    def proxy_cv_yolo_stop():
        try:
            r = requests.post(f"{cv_base}/yolo/stop", timeout=5)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    @app.get("/api/cv/yolo/status")
    def proxy_cv_yolo_status():
        try:
            r = requests.get(f"{cv_base}/yolo/status", timeout=5)
            return r.json()
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # --------------------------------------------------------
    # 单项调用（solo）：/api/solo/{caps,llm,asr,tts,cv}
    # 挂不上也不影响主控启动（只是没有这几个口子）
    # --------------------------------------------------------
    try:
        from .solo_api import register as _solo_register
        _solo_register(
            app,
            cv_base=cv_base,
            asr_base=asr_base,
            get_ctrl=lambda: getattr(on_user_text, "__self__", None),
        )
    except Exception as _e:
        print(f"{_ts()} [WebUI] solo 接口挂载失败: "
              f"{type(_e).__name__}: {_e}")

    # --------------------------------------------------------
    # 所有路由注册完毕，返回 app
    # --------------------------------------------------------
    return app


# ============================================================
# WebUIServer
# ============================================================

class WebUIServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 8095,
                 controller_cfg=None, on_user_text=None,
                 on_history=None, on_clear_history=None,
                 on_speak=None, on_notice=None, on_notices=None):
        self.host = host
        self.port = port
        self.error = ""
        self.broadcaster = EventBroadcaster()
        self.app = create_app(self.broadcaster, controller_cfg=controller_cfg,
                              on_user_text=on_user_text,
                              on_history=on_history,
                              on_clear_history=on_clear_history,
                              on_speak=on_speak,
                              on_notice=on_notice,
                              on_notices=on_notices)
        self.attach_manager = getattr(self.app.state, "attach_manager", None)
        if self.attach_manager is not None:
            self.attach_manager.set_probe_port(self.port)
        self.virtualio = getattr(self.app.state, "virtualio", None)
        if self.virtualio is not None:
            try:
                self.virtualio.set_port(self.port)
            except Exception:
                pass
        self.speaker = getattr(self.app.state, "speaker", None)
        self.wireless = getattr(self.app.state, "wireless", None)
        self._thread: Optional[threading.Thread] = None
        self._server = None

    def _bind_socket(self):
        """自己 bind 监听端口，成功就把这个 socket 交给 uvicorn 用；绑不上返回 None。

        为什么不是"先试绑一次、关掉、再让 uvicorn 自己绑"：
        · Windows 上 SO_REUSEADDR 的语义和 Linux 不同（它允许抢绑别人正在用的端口），
          于是可能出现"试绑通过、uvicorn 真绑失败"，还是一条 10048 的假成功；
        · 两次 bind 之间本来就存在竞态。
        现在探测和真绑是同一个 socket —— 绑上了才算起来，绑不上就没有「已就绪」这句话。
        """
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if not sys.platform.startswith("win"):
            # POSIX 上要和 asyncio/uvicorn 的默认行为一致，否则刚停就重启会卡在 TIME_WAIT
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            except OSError:
                pass
        try:
            s.bind((self.host, self.port))
        except OSError as e:
            try:
                s.close()
            except Exception:
                pass
            self.error = (f"端口 {self.port} 已经被占用了 —— 多半是上一个控制器还没退。"
                          f"请先点「停止服务」，或手动关掉那个进程再启动。"
                          f"（系统原话：{e.strerror or e}）")
            return None
        return s

    def start(self) -> bool:
        sock = self._bind_socket()
        if sock is None:
            print(f"{_ts()} [WebUI] 启动失败：{self.error}")
            return False
        try:
            if self.attach_manager is not None:
                self.attach_manager.ensure_reverse_probe()
        except Exception as e:
            print(f"{_ts()} [WebUI] 建立推流探测反向通道失败（忽略）: {e}")
        import uvicorn
        # host / port 不再交给 uvicorn（socket 已经绑好了），免得它再绑一次
        config = uvicorn.Config(self.app, log_level="warning", access_log=False)
        self._server = uvicorn.Server(config)

        def _run():
            try:
                self._server.run(sockets=[sock])
            finally:
                try:
                    sock.close()
                except Exception:
                    pass

        self._thread = threading.Thread(target=_run, daemon=True, name="WebUI")
        self._thread.start()
        return True

    def stop(self):
        if self._server is not None:
            self._server.should_exit = True
        if getattr(self, "virtualio", None) is not None:
            try:
                self.virtualio.stop_all()
            except Exception as e:
                print(f"{_ts()} [WebUI] 停止虚拟输出失败: "
                      f"{type(e).__name__}: {e}")
        if getattr(self, "speaker", None) is not None:
            try:
                self.speaker.stop()
            except Exception as e:
                print(f"{_ts()} [WebUI] 停止手机扬声器失败: "
                      f"{type(e).__name__}: {e}")
        if getattr(self, "wireless", None) is not None:
            try:
                self.wireless.stop()
            except Exception as e:
                print(f"{_ts()} [WebUI] 停止无线接入失败: "
                      f"{type(e).__name__}: {e}")

    def broadcast(self, event_type: str, event: dict):
        self.broadcaster.broadcast(event_type, event)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"