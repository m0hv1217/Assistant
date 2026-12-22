# -*- coding: utf-8 -*-
"""HiveLink 网络小工具：错误、信封、原始 HTTP/1.1 keep-alive 客户端、TLS 服务端骨架。"""
from __future__ import annotations

import json
import socket
import ssl
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple

from . import PROTO

ERROR_STATUS = {
    "bad_request": 400,
    "unauthorized": 401,
    "forbidden": 403,
    "not_found": 404,
    "conflict": 409,
    "expired": 410,
    "rate_limited": 429,
    "internal": 500,
    "unavailable": 503,
}

MAX_HTTP_BODY = 1024 * 1024


def now_ms() -> int:
    return int(time.time() * 1000)


def json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class HiveError(Exception):
    """带协议错误码的异常。"""

    def __init__(self, code: str, message: str, retryable: bool = False, status: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = bool(retryable)
        self.status = status if status is not None else ERROR_STATUS.get(code, 400)


def envelope(body: Any, message_id: Optional[str] = None, created_at: Optional[int] = None) -> Dict[str, Any]:
    return {
        "proto": PROTO,
        "message_id": message_id or str(uuid.uuid4()),
        "created_at": now_ms() if created_at is None else int(created_at),
        "body": body,
    }


def error_envelope(code: str, message: str, retryable: bool = False, message_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "proto": PROTO,
        "message_id": message_id or str(uuid.uuid4()),
        "created_at": now_ms(),
        "error": {
            "code": code,
            "message": str(message),
            "retryable": bool(retryable),
        },
    }


def unwrap_envelope(payload: Any) -> Tuple[Any, Dict[str, Any]]:
    """兼容带轻信封与裸 body；返回 (body, meta)。"""
    if not isinstance(payload, dict):
        raise HiveError("bad_request", "JSON body 必须是对象")
    if "body" in payload and ("proto" in payload or "message_id" in payload):
        proto = payload.get("proto")
        if proto is not None and proto != PROTO:
            raise HiveError("bad_request", "不支持的协议版本")
        meta = {
            "message_id": payload.get("message_id"),
            "created_at": payload.get("created_at"),
        }
        body = payload.get("body")
        if not isinstance(body, dict):
            raise HiveError("bad_request", "信封 body 必须是对象")
        return body, meta
    return payload, {}


class RawHttpConnection:
    """基于已建立 socket 的 HTTP/1.1 keep-alive 客户端（支持 TLS socket）。"""

    def __init__(self, sock: socket.socket, host: str, port: int, timeout: float = 5.0):
        self.sock = sock
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._rfile = sock.makefile("rb")
        self.closed = False

    def _readline(self) -> bytes:
        line = self._rfile.readline(65537)
        if not line:
            raise ConnectionError("连接已关闭")
        if len(line) > 65536:
            raise HiveError("bad_request", "HTTP 头过长")
        return line

    def _read_exact(self, length: int) -> bytes:
        chunks = []
        remaining = length
        while remaining > 0:
            part = self._rfile.read(remaining)
            if not part:
                raise ConnectionError("响应体提前结束")
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks)

    def _read_chunked(self) -> bytes:
        parts = []
        while True:
            line = self._readline().strip()
            if b";" in line:
                line = line.split(b";", 1)[0]
            if not line:
                continue
            try:
                size = int(line, 16)
            except ValueError as exc:
                raise HiveError("bad_request", "非法 chunked 响应") from exc
            if size == 0:
                while True:
                    trailer = self._readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            parts.append(self._read_exact(size))
            crlf = self._rfile.read(2)
            if crlf != b"\r\n":
                raise ConnectionError("chunk 结尾不合法")
        return b"".join(parts)

    def request_bytes(self, method: str, path: str, body: Optional[bytes] = None,
                      headers: Optional[Dict[str, str]] = None, close: bool = False) -> Tuple[int, Dict[str, str], bytes]:
        method = method.upper()
        hdrs: Dict[str, str] = {
            "Host": f"{self.host}:{self.port}",
            "Accept": "application/json",
            "Connection": "close" if close else "keep-alive",
        }
        if body is not None or method in ("POST", "PUT", "PATCH"):
            hdrs["Content-Type"] = "application/json; charset=utf-8"
            hdrs["Content-Length"] = str(len(body or b""))
        if headers:
            hdrs.update(headers)
        lines = [f"{method} {path} HTTP/1.1"]
        lines.extend(f"{k}: {v}" for k, v in hdrs.items())
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        self.sock.sendall(head + (body or b""))
        return self.read_response(method)

    def read_response(self, method: str = "GET") -> Tuple[int, Dict[str, str], bytes]:
        status_line = self._readline()
        while status_line in (b"\r\n", b"\n"):
            status_line = self._readline()
        try:
            text = status_line.decode("iso-8859-1").strip()
            parts = text.split(" ", 2)
            if len(parts) < 2 or not parts[0].startswith("HTTP/"):
                raise ValueError("bad status line")
            status = int(parts[1])
        except Exception as exc:
            raise HiveError("bad_request", "无法解析 HTTP 响应状态行") from exc
        headers: Dict[str, str] = {}
        while True:
            line = self._readline()
            if line in (b"\r\n", b"\n"):
                break
            if b":" not in line:
                continue
            k, v = line.decode("iso-8859-1").split(":", 1)
            headers[k.strip().lower()] = v.strip()
        if method.upper() == "HEAD":
            body = b""
        elif headers.get("transfer-encoding", "").lower() == "chunked":
            body = self._read_chunked()
        elif "content-length" in headers:
            try:
                length = int(headers["content-length"])
            except ValueError as exc:
                raise HiveError("bad_request", "非法 Content-Length") from exc
            if length < 0 or length > 16 * 1024 * 1024:
                raise HiveError("bad_request", "Content-Length 超限")
            body = self._read_exact(length)
        else:
            body = self._rfile.read()
            self.closed = True
        conn_hdr = headers.get("connection", "").lower()
        if conn_hdr == "close" or (status_line.startswith(b"HTTP/1.0") and conn_hdr != "keep-alive"):
            self.closed = True
        return status, headers, body

    def request_json(self, method: str, path: str, body: Any = None,
                     wrap_envelope: bool = False, close: bool = False,
                     headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], Any]:
        if body is None:
            encoded = None
        else:
            payload = envelope(body) if wrap_envelope else body
            encoded = json_bytes(payload)
        status, hdrs, raw = self.request_bytes(method, path, encoded, headers=headers, close=close)
        if not raw:
            return status, hdrs, None
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HiveError("bad_request", "对端响应不是 UTF-8 JSON") from exc
        return status, hdrs, obj

    def close(self) -> None:
        self.closed = True
        try:
            self._rfile.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def open_raw_http(host: str, port: int, ssl_context: Optional[ssl.SSLContext] = None,
                  timeout: float = 5.0, server_hostname: Optional[str] = None) -> RawHttpConnection:
    sock = socket.create_connection((host, int(port)), timeout=timeout)
    try:
        sock.settimeout(timeout)
        if ssl_context is not None:
            sock = ssl_context.wrap_socket(sock, server_hostname=server_hostname)
        return RawHttpConnection(sock, host, int(port), timeout=timeout)
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


class TLSHandlerMixin:
    """在 ThreadingHTTPServer 工作线程内完成 TLS 握手与对端鉴权。"""

    timeout = 600

    def setup(self) -> None:  # type: ignore[override]
        self._hive_tls_ok = False
        self._hive_peer = None
        try:
            raw = self.request
            raw.settimeout(float(getattr(self.server, "handshake_timeout", 5.0)))
            provider: Callable[[], ssl.SSLContext] = self.server.context_provider  # type: ignore[attr-defined]
            ctx = provider()
            tls = ctx.wrap_socket(raw, server_side=True)
            tls.settimeout(self.timeout)
            self.request = tls
            self.connection = tls
            auth = getattr(self.server, "authenticator", None)
            if auth is not None:
                peer = auth(tls)
                if not peer:
                    try:
                        tls.close()
                    except Exception:
                        pass
                    return
                self._hive_peer = peer
            self._hive_tls_ok = True
            super().setup()
        except Exception:
            self._hive_tls_ok = False
            try:
                self.request.close()
            except Exception:
                pass
            return

    def handle(self) -> None:  # type: ignore[override]
        if not getattr(self, "_hive_tls_ok", False):
            return
        return super().handle()

    def finish(self) -> None:  # type: ignore[override]
        if not getattr(self, "_hive_tls_ok", False):
            return
        try:
            super().finish()
        except Exception:
            pass
        conn = getattr(self, "connection", None)
        if conn is None:
            return
        try:
            if isinstance(conn, ssl.SSLSocket):
                # Windows + OpenSSL 1.1.1 下紧接着 close() 会丢掉最后一条 TLS 记录
                # （响应体/响应头）。先发 close_notify（unwrap）让数据真正出队，
                # 再关闭底层 socket；对端已断开时退回写端 shutdown。
                try:
                    conn.settimeout(0.5)
                except Exception:
                    pass
                try:
                    conn.unwrap()
                except Exception:
                    try:
                        conn.shutdown(socket.SHUT_WR)
                    except Exception:
                        pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


class TLSThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, context_provider: Callable[[], ssl.SSLContext],
                 authenticator: Optional[Callable[[ssl.SSLSocket], Optional[Dict[str, Any]]]] = None,
                 handshake_timeout: float = 5.0, error_logger: Optional[Callable[[str], None]] = None):
        self.context_provider = context_provider
        self.authenticator = authenticator
        self.handshake_timeout = handshake_timeout
        self.error_logger = error_logger
        super().__init__(server_address, handler_cls)

    def handle_error(self, request, client_address) -> None:  # noqa: D401
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError, OSError)):
            # TLS 1.2、无客户端证书、断连等都属于预期拒绝，不打印堆栈。
            return
        if self.error_logger:
            try:
                self.error_logger("HTTP 工作线程异常: %s" % type(exc).__name__)
            except Exception:
                pass