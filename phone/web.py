# -*- coding: utf-8 -*-
"""网关的两个 HTTP 端点（面板 / 手机推送）。"""
from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .panel import PANEL_HTML

MAX_BODY_BYTES = 256 * 1024


def friendly_error(exc: Exception) -> str:
    return str(exc) or f"{type(exc).__name__}"


class GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, gateway: Any, role: str):
        self.gateway = gateway
        self.role = role
        super().__init__(address, handler)


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "MuPhoneGateway/1.0"
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        return

    @property
    def gateway(self):
        return self.server.gateway  # type: ignore[attr-defined]

    @property
    def role(self) -> str:
        return self.server.role  # type: ignore[attr-defined]

    def _send(self, status: int, data: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, obj: Any) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, data, "application/json; charset=utf-8")

    def _send_text(self, status: int, text: str) -> None:
        self._send(status, text.encode("utf-8"), "text/plain; charset=utf-8")

    def _read_json_body(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        if length <= 0:
            raise ValueError("请求体为空")
        if length > MAX_BODY_BYTES:
            raise OverflowError("请求体太大")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("请求体没读完")
        try:
            return json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:
            raise ValueError(f"请求体不是 JSON：{exc}") from exc

    # ------------------------------------------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if self.role == "push":
            self._send_text(404, "这里只接 POST /ai 与 POST /status")
            return
        if path == "/":
            self._send(200, PANEL_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/state":
            self._send_json(200, self.gateway.state())
            return
        if path == "/brief":
            self._send_json(200, {"ok": True, "text": self.gateway.brief_text()})
            return
        if path == "/recent":
            q = parse_qs(parsed.query)
            try:
                limit = int((q.get("limit") or ["20"])[0])
            except Exception:
                limit = 20
            limit = max(1, min(200, limit))
            items = self.gateway.store.recent(limit)
            self._send_json(200, {"ok": True, "count": len(items), "items": items})
            return
        if path == "/snapshot.jpg":
            try:
                jpg = self.gateway.snapshot_jpg()
            except Exception as exc:
                self._send_json(503, {"ok": False, "error": friendly_error(exc)})
                return
            self._send(200, jpg, "image/jpeg")
            return
        self._send_json(404, {"ok": False, "error": "没有这个接口"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/status":
            try:
                payload = self._read_json_body()
            except OverflowError:
                self._send_json(413, {"ok": False, "error": "请求体超过 256 KB"})
                return
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            try:
                result = self.gateway.ingest_status(payload, self.client_address[0])
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": friendly_error(exc)})
                return
            self._send_json(200 if result.get("ok") else 400, result)
            return
        if path == "/ai":
            try:
                payload = self._read_json_body()
            except OverflowError:
                self._send_json(413, {"ok": False, "error": "请求体超过 256 KB"})
                return
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            try:
                result = self.gateway.ingest_push(payload)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": friendly_error(exc)})
                return
            self._send_json(200 if result.get("ok") else 400, result)
            return
        if self.role == "panel" and path == "/reload":
            try:
                result = self.gateway.reload_config()
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": friendly_error(exc)})
                return
            self._send_json(200, result)
            return
        if self.role == "panel" and path == "/stranger":
            try:
                payload = self._read_json_body()
            except OverflowError:
                self._send_json(413, {"ok": False, "error": "请求体超过 256 KB"})
                return
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"ok": False, "error": "请求体必须是 JSON 对象"})
                return
            try:
                result = self.gateway.update_stranger_cfg(payload)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": friendly_error(exc)})
                return
            self._send_json(200, result)
            return
        self._send_json(404, {"ok": False, "error": "没有这个接口"})
