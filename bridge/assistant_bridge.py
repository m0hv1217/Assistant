# -*- coding: utf-8 -*-
"""家庭助手 · QQ 桥接服务（给 AstrBot / DSH 这类外部智能体调用）。

为什么单独一个服务：外部调用者不该直接打 Controller 的页面接口（没有鉴权、
还会把网页 SSE 搞乱）。这里只做两件事：健康检查、转发一句话给助手并取回回答。

设计原则：
  · 纯标准库（http.server），**不引入任何新依赖**，双击/命令行都能起；
  · 只读转发，不碰麦克风、不碰 TTS（要播报由助手自己的流程决定）；
  · 令牌可选：不填则只允许本机访问（绑定 127.0.0.1）；
  · 任何异常都返回 JSON，绝不把 traceback 丢给外部调用者。

配置：config/bridge.json
    {"port": 8097, "token": "", "controller": "http://127.0.0.1:8095", "timeout": 120}

接口：
    GET  /health          → {"ok":true,"controller":{"reachable":true,...}}
    POST /chat {"text":…} → {"ok":true,"text":"助手回答","elapsed":1.2}
    GET  /                → 极简说明页（浏览器打开能看到"桥在跑"）
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = ROOT / "config" / "bridge.json"

DEFAULTS = {
    "port": 8097,
    "token": "",                 # 空 = 不需要令牌（只绑本机）
    "controller": "http://127.0.0.1:8095",
    "timeout": 120,
    "max_chars": 500,            # 单句上限，防止外部塞长文
}


def load_cfg() -> dict:
    cfg = dict(DEFAULTS)
    try:
        if CFG_PATH.is_file():
            cfg.update(json.loads(CFG_PATH.read_text(encoding="utf-8")) or {})
    except Exception as e:  # 配置坏了也要能起来
        print(f"[Bridge] 配置读取失败（用默认值）: {type(e).__name__}: {e}")
    return cfg


CFG = load_cfg()


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def controller_alive(base: str, timeout: float = 2.0) -> tuple[bool, str]:
    """探一下 Controller 在不在（连不上/超时都算不在）。"""
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/health", timeout=timeout) as r:
            body = r.read(2000).decode("utf-8", "replace")
        return True, body[:200]
    except Exception as e:
        return False, f"{type(e).__name__}"


def ask_controller(text: str) -> dict:
    """把一句话交给 Controller 的打字接口，返回助手回答。"""
    url = f"{CFG['controller'].rstrip('/')}/api/chat"
    payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    # 先 2 秒快探：助手没启动时立刻回话，别让对面干等 120 秒
    alive, _ = controller_alive(str(CFG["controller"]), timeout=2.0)
    if not alive:
        return {"ok": False, "error": "家里助手没启动（控制器不在线）",
                "elapsed": round(time.time() - t0, 2)}
    try:
        with urllib.request.urlopen(req, timeout=float(CFG["timeout"])) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"控制器返回 HTTP {e.code}", "elapsed": time.time() - t0}
    except Exception as e:
        return {"ok": False, "error": f"连不上控制器（{type(e).__name__}）",
                "elapsed": time.time() - t0}

    out = {
        "ok": bool(data.get("ok")),
        "text": str(data.get("text") or ""),
        "elapsed": round(float(data.get("elapsed") or (time.time() - t0)), 2),
    }
    if not out["ok"]:
        out["error"] = str(data.get("error") or "助手没有回答")
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "AssistantBridge/1.0"

    # ---- 工具 ----
    def _send(self, obj: dict, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self) -> bool:
        token = str(CFG.get("token") or "").strip()
        if not token:
            return True
        given = (self.headers.get("X-Bridge-Token") or "").strip()
        if not given:
            # 也允许 ?token=xxx，方便浏览器/简单脚本
            if "?" in self.path:
                q = self.path.split("?", 1)[1]
                for part in q.split("&"):
                    if part.startswith("token="):
                        given = part[6:]
        return given == token

    def log_message(self, fmt, *args):   # 少噪音，只留我们自己打的
        return

    # ---- 路由 ----
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            alive, info = controller_alive(str(CFG["controller"]))
            self._send({"ok": True, "bridge": "home-assistant",
                        "controller": {"url": CFG["controller"],
                                       "reachable": alive, "detail": info}})
            return
        if path in ("/", "/index.html"):
            html = (
                "<meta charset='utf-8'><title>家庭助手桥</title>"
                "<h3>家庭助手 · QQ 桥接服务</h3>"
                f"<p>运行中，端口 <b>{CFG['port']}</b>。</p>"
                "<p>GET <code>/health</code> 看状态；POST <code>/chat</code> "
                "带 <code>{\"text\":\"你好\"}</code> 问助手。</p>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        self._send({"ok": False, "error": "未知路径"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/chat":
            self._send({"ok": False, "error": "未知路径"}, 404)
            return
        if not self._auth_ok():
            self._send({"ok": False, "error": "令牌不对"}, 401)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
        except Exception:
            self._send({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            return
        text = str((data or {}).get("text") or "").strip()
        if not text:
            self._send({"ok": False, "error": "text 为空"}, 400)
            return
        limit = int(CFG.get("max_chars") or 500)
        if len(text) > limit:
            self._send({"ok": False, "error": f"太长了（上限 {limit} 字）"}, 400)
            return

        print(f"{_ts()} [Bridge] 收到: {text[:30]}")
        res = ask_controller(text)
        print(f"{_ts()} [Bridge] 回答: "
              f"{(res.get('text') or res.get('error') or '')[:30]}"
              f"（{res.get('elapsed')}s）")
        self._send(res)


def main() -> None:
    port = int(CFG["port"])
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("=" * 66)
    print(" 家庭助手 · QQ 桥接服务")
    print("=" * 66)
    print(f"  地址:    http://127.0.0.1:{port}")
    print(f"  控制器:  {CFG['controller']}")
    print(f"  令牌:    {'已设置' if CFG.get('token') else '未设置（只接受本机访问）'}")
    alive, _ = controller_alive(str(CFG["controller"]))
    print(f"  控制器在线: {'是' if alive else '否（助手还没启动，桥仍可运行）'}")
    print("  按 Ctrl+C 停止")
    print("=" * 66)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[Bridge] 已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
