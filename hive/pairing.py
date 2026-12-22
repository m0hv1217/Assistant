# -*- coding: utf-8 -*-
"""HiveLink 配对：6 位码窗口、临时 TLS 1.3 单向端口、双方独立确认、SAS、限速与一次性 pair_id。"""
from __future__ import annotations

import collections
import hmac
import json
import math
import re
import secrets
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization

from . import (
    PAIR_DOMAIN,
    PAIR_LOCK_SECONDS,
    PAIR_MAX_WRONG,
    PAIR_WINDOW_TTL_S,
    PROTO,
)
from . import jcs
from . import client as hive_client
from .identity import (
    Identity,
    b64e,
    cert_pem_from_der,
    display_fingerprint,
    fingerprint_from_cert_der,
    is_hex32,
    load_cert_pem,
    sign_domain_payload,
    spki_der_from_public_key,
    validate_uuid4,
    verify_domain_payload_b64,
    verify_key_fingerprint_consistency,
)
from .store import TrustStore
from .wire import (
    HiveError,
    MAX_HTTP_BODY,
    TLSHandlerMixin,
    TLSThreadingHTTPServer,
    envelope,
    error_envelope,
    json_bytes,
    now_ms,
    unwrap_envelope,
)

PAIR_BEGIN_PATH = "/hive/v0/pair/begin"
PAIR_ACCEPT_PATH = "/hive/v0/pair/accept"
PAIR_CANCEL_PATH = "/hive/v0/pair/cancel"
NONCE_RE = re.compile(r"^[0-9a-fA-F]{32}$")
CODE_RE = re.compile(r"^[0-9]{6}$")


def build_pair_context(proto: str, pair_id: str, a_node_id: str, b_node_id: str,
                       a_key_fingerprint: str, b_key_fingerprint: str,
                       nonce_a: str, nonce_b: str) -> Dict[str, Any]:
    return {
        "proto": proto,
        "pair_id": pair_id,
        "a_node_id": a_node_id,
        "b_node_id": b_node_id,
        "a_key_fingerprint": a_key_fingerprint,
        "b_key_fingerprint": b_key_fingerprint,
        "nonce_a": nonce_a,
        "nonce_b": nonce_b,
    }


def compute_sas(ctx: Dict[str, Any]) -> str:
    digest = __import__("hashlib").sha256(jcs.dumps(ctx)).hexdigest()
    return f"{digest[0:4].upper()}-{digest[4:8].upper()}"


def sign_pair_context(identity: Identity, ctx: Dict[str, Any]) -> str:
    return sign_domain_payload(identity.private_key, PAIR_DOMAIN, jcs.dumps(ctx))


def verify_pair_context_signature(public_key: Any, ctx: Dict[str, Any], sig_b64: str) -> bool:
    return verify_domain_payload_b64(public_key, PAIR_DOMAIN, jcs.dumps(ctx), sig_b64)


class PairRateLimiter:
    """按 IP 每分钟 10 次尝试；连续错 5 次锁 60 秒；另有宽松全局上限。"""

    def __init__(self, clock: Callable[[], float] = time.time,
                 per_ip_limit: int = 10, global_limit: int = 60,
                 wrong_limit: int = PAIR_MAX_WRONG, lock_seconds: float = PAIR_LOCK_SECONDS,
                 window_seconds: float = 60.0):
        self.clock = clock
        self.per_ip_limit = int(per_ip_limit)
        self.global_limit = int(global_limit)
        self.wrong_limit = int(wrong_limit)
        self.lock_seconds = float(lock_seconds)
        self.window_seconds = float(window_seconds)
        self._lock = threading.Lock()
        self._attempts_ip: Dict[str, Deque[float]] = collections.defaultdict(collections.deque)
        self._attempts_global: Deque[float] = collections.deque()
        self._wrong: Dict[str, int] = collections.defaultdict(int)
        self._locked_until: Dict[str, float] = {}

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.window_seconds
        for q in list(self._attempts_ip.values()):
            while q and q[0] < cutoff:
                q.popleft()
        while self._attempts_global and self._attempts_global[0] < cutoff:
            self._attempts_global.popleft()
        for ip, until in list(self._locked_until.items()):
            if until <= now:
                self._locked_until.pop(ip, None)
                self._wrong.pop(ip, None)

    def check_and_record(self, ip: str) -> None:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            until = self._locked_until.get(ip)
            if until is not None and now < until:
                retry = max(1, int(math.ceil(until - now)))
                raise HiveError("rate_limited", f"错误次数过多，请 {retry} 秒后重试", retryable=True)
            q = self._attempts_ip[ip]
            if len(q) >= self.per_ip_limit or len(self._attempts_global) >= self.global_limit:
                raise HiveError("rate_limited", "配对尝试过于频繁，请稍后重试", retryable=True)
            q.append(now)
            self._attempts_global.append(now)

    def record_wrong(self, ip: str) -> None:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            self._wrong[ip] += 1
            if self._wrong[ip] >= self.wrong_limit:
                self._locked_until[ip] = now + self.lock_seconds

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._wrong.pop(ip, None)

    def remaining_lock(self, ip: str) -> float:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            until = self._locked_until.get(ip)
            return max(0.0, (until - now) if until else 0.0)


def _read_json_body(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    raw_len = handler.headers.get("Content-Length")
    if raw_len is None:
        length = 0
    else:
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise HiveError("bad_request", "非法 Content-Length") from exc
    if length < 0 or length > MAX_HTTP_BODY:
        raise HiveError("bad_request", "请求体过大")
    raw = handler.rfile.read(length) if length else b""
    if len(raw) != length:
        raise HiveError("bad_request", "请求体不完整")
    if not raw:
        return {}
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise HiveError("bad_request", "请求体不是合法 UTF-8 JSON") from exc
    if not isinstance(obj, dict):
        raise HiveError("bad_request", "JSON body 必须是对象")
    return obj


class PairHTTPHandler(TLSHandlerMixin, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, fmt: str, *args: Any) -> None:
        mgr = getattr(self.server, "pairing_manager", None)
        if mgr:
            try:
                mgr.log(f"[hive-pair] {self.command} {urlsplit(self.path).path} -> {args[1] if len(args) > 1 else ''}")
            except Exception:
                pass

    def _send_json(self, status: int, obj: Dict[str, Any]) -> None:
        data = json_bytes(obj)
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except Exception as exc:
            mgr = getattr(self.server, "pairing_manager", None)
            if mgr is not None:
                try:
                    mgr.log(f"[hive-pair] 响应写出失败: {type(exc).__name__}")
                except Exception:
                    pass
        finally:
            self.close_connection = True

    def _send_error(self, exc: HiveError) -> None:
        self._send_json(exc.status, error_envelope(exc.code, exc.message, exc.retryable))

    def _dispatch(self, method: str) -> None:
        mgr = getattr(self.server, "pairing_manager", None)
        if mgr is None:
            self._send_error(HiveError("unavailable", "配对服务未就绪"))
            return
        path = urlsplit(self.path).path
        if path not in (PAIR_BEGIN_PATH, PAIR_ACCEPT_PATH, PAIR_CANCEL_PATH):
            self._send_error(HiveError("not_found", "配对端口仅提供 /hive/v0/pair/*"))
            return
        if method != "POST":
            self._send_error(HiveError("not_found", "配对端口仅接受 POST"))
            return
        try:
            raw = _read_json_body(self)
            body, _meta = unwrap_envelope(raw)
            ip = self.client_address[0]
            if path == PAIR_BEGIN_PATH:
                result = mgr.pair_begin(ip, body)
            elif path == PAIR_ACCEPT_PATH:
                result = mgr.pair_accept(ip, body)
            else:
                result = mgr.pair_cancel(ip, body)
            self._send_json(200, envelope(result))
        except HiveError as exc:
            self._send_error(exc)
        except Exception as exc:
            mgr.log(f"[hive-pair] 处理异常: {type(exc).__name__}")
            self._send_error(HiveError("internal", "配对服务内部错误"))

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")


class PairingManager:
    def __init__(self, service: Any, preferred_pair_port: int = 0,
                 log: Optional[Callable[[str], None]] = None,
                 now_fn: Callable[[], int] = now_ms,
                 clock: Callable[[], float] = time.time):
        self.service = service
        self.preferred_pair_port = int(preferred_pair_port or 0)
        self.log = log or getattr(service, "log", None) or (lambda _m: None)
        self.now_fn = now_fn
        self._lock = threading.RLock()
        self._window: Optional[Dict[str, Any]] = None
        self._pending: Dict[str, Dict[str, Any]] = {}
        self._outgoing: collections.OrderedDict[str, Dict[str, Any]] = collections.OrderedDict()
        self._used: Deque[str] = collections.deque()
        self._used_set = set()
        self._rate = PairRateLimiter(clock=clock)
        self._server: Optional[TLSThreadingHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._pair_ctx: Optional[ssl.SSLContext] = None
        self._stop = threading.Event()
        self._housekeeping: Optional[threading.Thread] = None
        self._retry_active = set()
        self._accept_locks: Dict[str, threading.Lock] = {}

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if self._housekeeping and self._housekeeping.is_alive():
            return
        self._stop.clear()
        self._housekeeping = threading.Thread(target=self._housekeeping_loop,
                                              name="hive-pairing-housekeeping", daemon=True)
        self._housekeeping.start()

    def stop(self) -> None:
        self._stop.set()
        self.close_window()
        if self._housekeeping:
            self._housekeeping.join(timeout=2.0)

    def _housekeeping_loop(self) -> None:
        while not self._stop.wait(0.2):
            try:
                self._expire_if_needed()
            except Exception:
                pass
            with self._lock:
                while len(self._used) > 256:
                    old = self._used.popleft()
                    self._used_set.discard(old)
                now = self.now_fn()
                for out in self._outgoing.values():
                    if out.get("state") == "awaiting_confirm" and now >= int(out.get("expires_at", 0)):
                        out["state"] = "expired"

    def _notify_pairing_changed(self) -> None:
        cb = getattr(self.service, "on_pairing_changed", None)
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _notify_trust_changed(self) -> None:
        cb = getattr(self.service, "on_trust_changed", None)
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _build_pair_server_context(self) -> ssl.SSLContext:
        ident = self.service.identity
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(certfile=str(ident.cert_path), keyfile=str(ident.key_path))
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _start_server(self) -> Tuple[TLSThreadingHTTPServer, threading.Thread, ssl.SSLContext]:
        ctx = self._build_pair_server_context()
        try:
            srv = TLSThreadingHTTPServer(
                ("0.0.0.0", self.preferred_pair_port),
                PairHTTPHandler,
                context_provider=lambda: ctx,
                authenticator=None,
                handshake_timeout=5.0,
                error_logger=self.log,
            )
        except OSError as exc:
            raise HiveError("unavailable", f"配对端口绑定失败：{type(exc).__name__}") from exc
        srv.pairing_manager = self  # type: ignore[attr-defined]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1},
                              name="hive-pair-server", daemon=True)
        th.start()
        time.sleep(0.02)
        return srv, th, ctx

    def _stop_server(self, srv: Optional[TLSThreadingHTTPServer], th: Optional[threading.Thread]) -> None:
        if srv is None:
            return
        try:
            if th is not None and th.is_alive():
                srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
        if th is not None:
            try:
                th.join(timeout=2.0)
            except Exception:
                pass

    def _used_add(self, pair_id: str) -> None:
        if pair_id not in self._used_set:
            self._used_set.add(pair_id)
            self._used.append(pair_id)

    def _expire_if_needed(self) -> bool:
        to_stop: Optional[Tuple[Any, Any]] = None
        changed = False
        now = self.now_fn()
        with self._lock:
            w = self._window
            if w is not None and now >= int(w.get("expires_at", 0)):
                to_stop = (self._server, self._server_thread)
                self._server = None
                self._server_thread = None
                self._pair_ctx = None
                self._window = None
                for pid in list(self._pending.keys()):
                    self._used_add(pid)
                self._pending.clear()
                changed = True
        if to_stop is not None:
            self._stop_server(*to_stop)
        if changed:
            self._notify_pairing_changed()
        return changed

    # ---------- 窗口 ----------
    def open_window(self, ttl_s: Any = None) -> Dict[str, Any]:
        if ttl_s is None:
            ttl = PAIR_WINDOW_TTL_S
        else:
            if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)):
                raise HiveError("bad_request", "ttl_s 必须是数字")
            ttl = float(ttl_s)
            if ttl <= 0:
                raise HiveError("bad_request", "ttl_s 必须大于 0")
            ttl = min(ttl, float(PAIR_WINDOW_TTL_S))
        self.close_window()
        code = f"{secrets.randbelow(1_000_000):06d}"
        now = self.now_fn()
        expires_at = now + int(ttl * 1000)
        srv, th, ctx = self._start_server()
        pair_port = int(srv.server_address[1])
        with self._lock:
            self._window = {
                "code": code,
                "code_consumed": False,
                "expires_at": expires_at,
                "ttl_s": ttl,
                "pair_port": pair_port,
                "created_at": now,
            }
            self._server = srv
            self._server_thread = th
            self._pair_ctx = ctx
            for pid in list(self._pending.keys()):
                self._used_add(pid)
            self._pending.clear()
        self._notify_pairing_changed()
        return {"code": code, "pair_port": pair_port, "expires_at": expires_at}

    def close_window(self) -> Dict[str, Any]:
        to_stop: Optional[Tuple[Any, Any]] = None
        with self._lock:
            if self._window is not None or self._server is not None:
                to_stop = (self._server, self._server_thread)
            self._server = None
            self._server_thread = None
            self._pair_ctx = None
            self._window = None
            for pid in list(self._pending.keys()):
                self._used_add(pid)
            self._pending.clear()
        if to_stop is not None and to_stop[0] is not None:
            self._stop_server(*to_stop)
            self._notify_pairing_changed()
        return {"closed": True}

    def window_open(self) -> bool:
        self._expire_if_needed()
        with self._lock:
            w = self._window
            return bool(w and self.now_fn() < int(w["expires_at"]))

    # ---------- B 侧：pair/begin, accept, cancel ----------
    def _validate_peer_identity(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if body.get("proto") not in (None, PROTO):
            raise HiveError("bad_request", "配对请求协议版本不匹配")
        node_id = body.get("node_id")
        if not validate_uuid4(node_id) or node_id == self.service.identity.node_id:
            raise HiveError("bad_request", "对端 node_id 不合法")
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise HiveError("bad_request", "对端 name 不合法")
        name = name.strip()[:32]
        nonce_a = body.get("nonce_a")
        if not isinstance(nonce_a, str) or not NONCE_RE.fullmatch(nonce_a):
            raise HiveError("bad_request", "nonce_a 必须是 32 位十六进制")
        pub_b64 = body.get("identity_public_key")
        if not isinstance(pub_b64, str):
            raise HiveError("bad_request", "缺少 identity_public_key")
        try:
            pub, fp = verify_key_fingerprint_consistency(pub_b64, body.get("key_fingerprint"))
        except Exception as exc:
            raise HiveError("bad_request", "identity_public_key/key_fingerprint 不自洽") from exc
        key_version = body.get("key_version", 1)
        if isinstance(key_version, bool) or not isinstance(key_version, int) or key_version < 1:
            raise HiveError("bad_request", "key_version 不合法")
        cert_pem = body.get("identity_certificate") or ""
        if cert_pem:
            if not isinstance(cert_pem, str):
                raise HiveError("bad_request", "identity_certificate 不合法")
            try:
                cert = load_cert_pem(cert_pem)
                if fingerprint_from_cert_der(cert.public_bytes(serialization.Encoding.DER)) != fp:
                    raise ValueError("cert mismatch")
                cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
            except Exception as exc:
                raise HiveError("bad_request", "identity_certificate 与公钥不匹配") from exc
        main_port = body.get("main_port")
        if main_port is not None:
            if isinstance(main_port, bool) or not isinstance(main_port, int) or not (1 <= main_port <= 65535):
                raise HiveError("bad_request", "main_port 不合法")
        return {
            "node_id": node_id,
            "name": name,
            "identity_public_key": pub_b64,
            "key_fingerprint": fp,
            "key_version": key_version,
            "nonce_a": nonce_a,
            "identity_certificate": cert_pem,
            "main_port": main_port,
            "public_key": pub,
        }

    def _b_identity(self) -> Dict[str, Any]:
        ident = self.service.identity
        return {
            "node_id": ident.node_id,
            "name": ident.name,
            "identity_public_key": ident.identity_public_key,
            "identity_certificate": ident.cert_pem,
            "key_fingerprint": ident.key_fingerprint,
            "key_version": ident.key_version,
            "main_port": int(getattr(self.service, "port", 0) or 0),
        }

    def pair_begin(self, remote_ip: str, body: Dict[str, Any]) -> Dict[str, Any]:
        now = self.now_fn()
        with self._lock:
            w = self._window
            if w is None or now >= int(w["expires_at"]):
                raise HiveError("expired", "配对窗口已关闭或过期")
            self._rate.check_and_record(remote_ip)
            supplied_code = body.get("code")
            if isinstance(supplied_code, int) and not isinstance(supplied_code, bool):
                supplied_code = f"{supplied_code:06d}"
            if not isinstance(supplied_code, str) or not CODE_RE.fullmatch(supplied_code):
                self._rate.record_wrong(remote_ip)
                raise HiveError("bad_request", "配对码错误")
            if not hmac.compare_digest(supplied_code, str(w["code"])):
                self._rate.record_wrong(remote_ip)
                raise HiveError("bad_request", "配对码错误")
            if w.get("code_consumed"):
                raise HiveError("expired", "配对码已使用，请重新打开配对窗口")
            peer = self._validate_peer_identity(body)
            self._rate.record_success(remote_ip)
            pair_id = str(uuid.uuid4())
            nonce_b = secrets.token_hex(16)
            b_id = self._b_identity()
            ctx = build_pair_context(
                proto=PROTO,
                pair_id=pair_id,
                a_node_id=peer["node_id"],
                b_node_id=self.service.identity.node_id,
                a_key_fingerprint=peer["key_fingerprint"],
                b_key_fingerprint=self.service.identity.key_fingerprint,
                nonce_a=peer["nonce_a"],
                nonce_b=nonce_b,
            )
            sas = compute_sas(ctx)
            self._pending[pair_id] = {
                "pair_id": pair_id,
                "a": dict(peer),
                "b": dict(b_id),
                "ctx": ctx,
                "sas": sas,
                "created_at": now,
                "expires_at": int(w["expires_at"]),
                "b_confirmed": False,
                "a_verified": False,
                "a_sig_a": None,
                "accepted": False,
                "remote_ip": remote_ip,
            }
            w["code_consumed"] = True
            expires_in = max(1, int(math.ceil((int(w["expires_at"]) - now) / 1000.0)))
            result = {
                "pair_id": pair_id,
                "expires_in": expires_in,
                "expires_at": int(w["expires_at"]),
                "nonce_b": nonce_b,
                "peer": b_id,
                "a": {
                    "node_id": peer["node_id"],
                    "name": peer["name"],
                    "identity_public_key": peer["identity_public_key"],
                    "key_fingerprint": peer["key_fingerprint"],
                    "key_version": peer["key_version"],
                },
                "b": b_id,
            }
        if getattr(self.service, "audit", None):
            try:
                self.service.audit.write("pair_requested", peer_node_id=peer["node_id"],
                                         peer_name=peer["name"], sas=sas)
            except Exception:
                pass
        return result

    def pair_accept(self, remote_ip: str, body: Dict[str, Any]) -> Dict[str, Any]:
        pair_id = body.get("pair_id")
        sig_a = body.get("sig_a")
        if not isinstance(pair_id, str) or not pair_id:
            raise HiveError("bad_request", "缺少 pair_id")
        if not isinstance(sig_a, str) or not sig_a:
            raise HiveError("bad_request", "缺少 sig_a")
        now = self.now_fn()
        trust_to_write: Optional[Dict[str, Any]] = None
        sig_b: Optional[str] = None
        pending_peer: Optional[Dict[str, Any]] = None
        with self._lock:
            pending = self._pending.get(pair_id)
            if pending is None:
                if pair_id in self._used_set:
                    raise HiveError("expired", "pair_id 已使用或已失效")
                raise HiveError("expired", "pair_id 不存在或已过期")
            if pending.get("accepted"):
                raise HiveError("expired", "pair_id 已使用")
            if now >= int(pending.get("expires_at", 0)):
                self._pending.pop(pair_id, None)
                self._used_add(pair_id)
                raise HiveError("expired", "配对已过期")
            a = pending["a"]
            if not verify_pair_context_signature(a["public_key"], pending["ctx"], sig_a):
                if getattr(self.service, "audit", None):
                    try:
                        self.service.audit.write("pair_signature_rejected", peer_node_id=a["node_id"])
                    except Exception:
                        pass
                raise HiveError("forbidden", "sig_a 验签失败")
            pending["a_verified"] = True
            pending["a_sig_a"] = sig_a
            if not pending.get("b_confirmed"):
                raise HiveError("conflict", "等待本机用户确认配对", retryable=True)
            # 双方都确认：先原子写本地信任，再返回 sig_b。
            trust_to_write = {
                "peer_node_id": a["node_id"],
                "peer_identity_public_key": a["identity_public_key"],
                "key_fingerprint": a["key_fingerprint"],
                "key_version": a["key_version"],
                "paired_at": now,
                "peer_name": a["name"],
                "peer_certificate_pem": a.get("identity_certificate", ""),
                "peer_address": pending.get("remote_ip") or remote_ip,
                "peer_port": a.get("main_port"),
            }
            sig_b = sign_pair_context(self.service.identity, pending["ctx"])
            pending["accepted"] = True
            pending_peer = {"peer_node_id": a["node_id"], "name": a["name"]}
            self._pending.pop(pair_id, None)
            self._used_add(pair_id)
        try:
            self.service.trust_store.upsert_trusted(trust_to_write)
        except Exception as exc:
            self._notify_trust_changed()
            raise HiveError("internal", "写入信任记录失败") from exc
        self._notify_trust_changed()
        if getattr(self.service, "audit", None):
            try:
                self.service.audit.write("pair_trusted", peer_node_id=pending_peer["peer_node_id"],
                                         peer_name=pending_peer["name"])
            except Exception:
                pass
        return {"accepted": True, "sig_b": sig_b}

    def pair_cancel(self, remote_ip: str, body: Dict[str, Any]) -> Dict[str, Any]:
        pair_id = body.get("pair_id")
        if not isinstance(pair_id, str) or not pair_id:
            raise HiveError("bad_request", "缺少 pair_id")
        with self._lock:
            pending = self._pending.pop(pair_id, None)
            if pending is None:
                raise HiveError("expired", "pair_id 不存在或已失效")
            self._used_add(pair_id)
        return {"cancelled": True}

    # ---------- 管理面：B 侧确认 ----------
    def confirm_pending(self, pair_id: str) -> Dict[str, Any]:
        now = self.now_fn()
        with self._lock:
            pending = self._pending.get(pair_id)
            if pending is None:
                raise HiveError("expired", "待确认配对不存在或已失效")
            if now >= int(pending.get("expires_at", 0)):
                self._pending.pop(pair_id, None)
                self._used_add(pair_id)
                raise HiveError("expired", "配对已过期")
            pending["b_confirmed"] = True
            peer = {
                "node_id": pending["a"]["node_id"],
                "name": pending["a"]["name"],
                "key_fingerprint": pending["a"]["key_fingerprint"],
            }
            return {
                "state": "confirmed_peer",
                "pair_id": pair_id,
                "peer": peer,
                "sas": pending["sas"],
            }

    # ---------- 管理面：A 侧发起 / 确认 / 拒绝 ----------
    def _resolve_pair_endpoint(self, address: str) -> Tuple[str, int]:
        raw = str(address or "").strip()
        if not raw:
            raise HiveError("bad_request", "请输入被配对设备地址")
        port: Optional[int] = None
        host: str = ""
        if raw.startswith("hive-pair://"):
            rest = raw[len("hive-pair://"):].split("/", 1)[0]
            raw = "https://" + rest
        if raw.startswith("http://") or raw.startswith("https://"):
            u = urlsplit(raw)
            host = u.hostname or ""
            port = u.port
        elif raw.count(":") == 1 and raw.rsplit(":", 1)[1].isdigit():
            host, pstr = raw.rsplit(":", 1)
            port = int(pstr)
        else:
            host = raw
        if not host:
            raise HiveError("bad_request", "地址不合法")
        alias_hosts = {host}
        if host.lower() == "localhost":
            alias_hosts.add("127.0.0.1")
        rows = [d for d in self.service.discovery.get_discovered()
                if d.get("address") in alias_hosts and d.get("pairing") and d.get("pair_port")]
        if port is None:
            if not rows:
                raise HiveError("bad_request", "未发现该地址的配对窗口，请填写 IP:pair_port")
            if len(rows) > 1:
                raise HiveError("bad_request", "该地址有多个配对窗口，请填写 IP:pair_port")
            port = int(rows[0]["pair_port"])
        else:
            # 容错：若填的是发现列表中的主端口，自动改用该节点的配对端口。
            for row in rows:
                if int(row.get("port") or 0) == int(port) and row.get("pair_port"):
                    port = int(row["pair_port"])
                    break
        if port is None or not (1 <= port <= 65535):
            raise HiveError("bad_request", "配对端口不合法")
        return host, int(port)

    def start_outgoing(self, address: str, code: Any) -> Dict[str, Any]:
        host, pair_port = self._resolve_pair_endpoint(address)
        if isinstance(code, int) and not isinstance(code, bool):
            code_str = f"{code:06d}"
        else:
            code_str = str(code or "").strip()
        if not CODE_RE.fullmatch(code_str):
            raise HiveError("bad_request", "配对码必须是 6 位数字")
        ident = self.service.identity
        nonce_a = secrets.token_hex(16)
        payload = {
            "code": code_str,
            "proto": PROTO,
            "node_id": ident.node_id,
            "name": ident.name,
            "identity_public_key": ident.identity_public_key,
            "key_fingerprint": ident.key_fingerprint,
            "key_version": ident.key_version,
            "identity_certificate": ident.cert_pem,
            "nonce_a": nonce_a,
            "main_port": int(getattr(self.service, "port", 0) or 0),
        }
        resp = hive_client.pair_begin(host, pair_port, payload, timeout=10.0)
        body = resp["body"]
        peer = body.get("peer")
        if not isinstance(peer, dict):
            raise HiveError("bad_request", "对端配对响应缺少 peer")
        pair_id = body.get("pair_id")
        nonce_b = body.get("nonce_b")
        if not validate_uuid4(pair_id):
            raise HiveError("bad_request", "对端返回的 pair_id 不合法")
        if not isinstance(nonce_b, str) or not NONCE_RE.fullmatch(nonce_b):
            raise HiveError("bad_request", "对端返回的 nonce_b 不合法")
        b_node_id = peer.get("node_id")
        if not validate_uuid4(b_node_id) or b_node_id == ident.node_id:
            raise HiveError("bad_request", "对端 node_id 不合法")
        b_name = peer.get("name")
        if not isinstance(b_name, str) or not b_name:
            raise HiveError("bad_request", "对端 name 不合法")
        try:
            _b_pub, b_fp = verify_key_fingerprint_consistency(
                peer.get("identity_public_key"), peer.get("key_fingerprint")
            )
        except Exception as exc:
            raise HiveError("bad_request", "对端身份公钥/指纹不自洽") from exc
        tls_fp = resp.get("tls_fingerprint")
        if tls_fp != b_fp:
            raise HiveError("forbidden", "配对端口 TLS 证书指纹与对端声明身份不一致")
        b_key_version = peer.get("key_version", 1)
        if isinstance(b_key_version, bool) or not isinstance(b_key_version, int) or b_key_version < 1:
            b_key_version = 1
        b_main_port = peer.get("main_port")
        if isinstance(b_main_port, bool) or not isinstance(b_main_port, int) or not (1 <= b_main_port <= 65535):
            b_main_port = None
        if b_main_port is None:
            for d in self.service.discovery.get_discovered():
                if d.get("node_id") == b_node_id:
                    b_main_port = int(d.get("port") or 0) or None
                    break
        expires_at = body.get("expires_at")
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            exp_in = body.get("expires_in", 120)
            if isinstance(exp_in, bool) or not isinstance(exp_in, (int, float)):
                exp_in = 120
            expires_at = self.now_fn() + int(max(1.0, float(exp_in)) * 1000)
        ctx = build_pair_context(
            proto=PROTO,
            pair_id=pair_id,
            a_node_id=ident.node_id,
            b_node_id=b_node_id,
            a_key_fingerprint=ident.key_fingerprint,
            b_key_fingerprint=b_fp,
            nonce_a=nonce_a,
            nonce_b=nonce_b,
        )
        sas = compute_sas(ctx)
        peer_info = {
            "node_id": b_node_id,
            "name": b_name[:32],
            "identity_public_key": peer.get("identity_public_key"),
            "key_fingerprint": b_fp,
            "key_version": b_key_version,
            "main_port": b_main_port,
            "identity_certificate": peer.get("identity_certificate", ""),
        }
        outgoing = {
            "pair_id": pair_id,
            "peer": peer_info,
            "sas": sas,
            "ctx": ctx,
            "state": "awaiting_confirm",
            "created_at": self.now_fn(),
            "expires_at": int(expires_at),
            "pair_host": resp.get("peer_ip") or host,
            "pair_port": pair_port,
            "peer_cert_pem": resp.get("tls_cert_pem", ""),
            "sig_a": None,
        }
        with self._lock:
            self._outgoing[pair_id] = outgoing
            while len(self._outgoing) > 32:
                self._outgoing.popitem(last=False)
        return {
            "pair_id": pair_id,
            "peer": {
                "node_id": peer_info["node_id"],
                "name": peer_info["name"],
                "key_fingerprint": peer_info["key_fingerprint"],
            },
            "sas": sas,
            "state": "awaiting_confirm",
        }

    def _out_public(self, out: Dict[str, Any]) -> Dict[str, Any]:
        p = out["peer"]
        return {
            "pair_id": out["pair_id"],
            "peer": {
                "node_id": p["node_id"],
                "name": p["name"],
                "key_fingerprint": p["key_fingerprint"],
            },
            "sas": out["sas"],
            "state": out["state"],
        }

    def _attempt_accept(self, pair_id: str, allow_spawn: bool) -> Dict[str, Any]:
        # 手动确认与后台重试可能并发；串行化同一 pair_id 的 accept，避免后到者把状态误标 expired。
        with self._lock:
            pair_lock = self._accept_locks.setdefault(pair_id, threading.Lock())
        with pair_lock:
            with self._lock:
                cur = self._outgoing.get(pair_id)
                if cur is not None and cur.get("state") == "trusted":
                    return self._out_public(cur)
            return self._attempt_accept_inner(pair_id, allow_spawn)

    def _attempt_accept_inner(self, pair_id: str, allow_spawn: bool) -> Dict[str, Any]:
        with self._lock:
            out = self._outgoing.get(pair_id)
            if out is None:
                if pair_id in self._pending:
                    return self.confirm_pending(pair_id)
                raise HiveError("not_found", "配对请求不存在")
            if out["state"] == "trusted":
                return self._out_public(out)
            if out["state"] in ("cancelled", "denied"):
                raise HiveError("expired", "配对已取消")
            if self.now_fn() >= int(out.get("expires_at", 0)):
                out["state"] = "expired"
                raise HiveError("expired", "配对已过期")
            if out.get("sig_a") is None:
                out["sig_a"] = sign_pair_context(self.service.identity, out["ctx"])
            payload = {"pair_id": pair_id, "sig_a": out["sig_a"], "confirmed": True}
            host, port = out["pair_host"], int(out["pair_port"])
            expected_fp = out["peer"]["key_fingerprint"]
            ctx = dict(out["ctx"])
            peer = dict(out["peer"])
            peer_cert_pem = out.get("peer_cert_pem", "")
        try:
            resp = hive_client.pair_accept(host, port, payload, expected_fingerprint=expected_fp, timeout=10.0)
        except HiveError as exc:
            if exc.status == 409 or exc.code == "conflict":
                if allow_spawn:
                    self._ensure_retry_thread(pair_id)
                with self._lock:
                    out = self._outgoing.get(pair_id)
                    if out and out["state"] == "trusted":
                        return self._out_public(out)
                    return self._out_public(out) if out else {"state": "awaiting_confirm"}
            with self._lock:
                out = self._outgoing.get(pair_id)
                if out and out["state"] == "trusted":
                    return self._out_public(out)
                if exc.status == 410 or exc.code == "expired":
                    if out:
                        out["state"] = "expired"
                elif exc.status in (400, 403):
                    if out:
                        out["state"] = "failed"
            raise
        body = resp["body"]
        if not body.get("accepted") or not isinstance(body.get("sig_b"), str):
            with self._lock:
                out = self._outgoing.get(pair_id)
                if out:
                    out["state"] = "failed"
            raise HiveError("forbidden", "被配对端未接受确认")
        b_pub, b_fp = verify_key_fingerprint_consistency(
            peer["identity_public_key"], peer["key_fingerprint"]
        )
        if b_fp != expected_fp or not verify_pair_context_signature(b_pub, ctx, body["sig_b"]):
            with self._lock:
                out = self._outgoing.get(pair_id)
                if out:
                    out["state"] = "failed"
            raise HiveError("forbidden", "sig_b 验签失败，未写入信任")
        trust_rec = {
            "peer_node_id": peer["node_id"],
            "peer_identity_public_key": peer["identity_public_key"],
            "key_fingerprint": peer["key_fingerprint"],
            "key_version": peer.get("key_version", 1),
            "paired_at": self.now_fn(),
            "peer_name": peer["name"],
            "peer_certificate_pem": peer_cert_pem,
            "peer_address": host,
            "peer_port": peer.get("main_port"),
        }
        self.service.trust_store.upsert_trusted(trust_rec)
        with self._lock:
            out = self._outgoing.get(pair_id)
            if out:
                out["state"] = "trusted"
                out["trusted_at"] = self.now_fn()
                result = self._out_public(out)
            else:
                result = {"state": "trusted", "pair_id": pair_id}
        self._notify_trust_changed()
        if getattr(self.service, "audit", None):
            try:
                self.service.audit.write("pair_trusted", peer_node_id=peer["node_id"],
                                         peer_name=peer["name"], side="initiator")
            except Exception:
                pass
        return result

    def _ensure_retry_thread(self, pair_id: str) -> None:
        with self._lock:
            if pair_id in self._retry_active:
                return
            self._retry_active.add(pair_id)
        th = threading.Thread(target=self._retry_loop, args=(pair_id,),
                              name=f"hive-pair-retry-{pair_id[:8]}", daemon=True)
        th.start()

    def _retry_loop(self, pair_id: str) -> None:
        try:
            while not self._stop.is_set():
                with self._lock:
                    out = self._outgoing.get(pair_id)
                    if out is None or out.get("state") != "awaiting_confirm":
                        break
                    if self.now_fn() >= int(out.get("expires_at", 0)):
                        out["state"] = "expired"
                        break
                time.sleep(0.2)
                try:
                    self._attempt_accept(pair_id, allow_spawn=False)
                    with self._lock:
                        out = self._outgoing.get(pair_id)
                        if out and out.get("state") == "trusted":
                            break
                except HiveError as exc:
                    if exc.status in (400, 403, 410) or exc.code in ("expired", "not_found"):
                        break
                    continue
                except Exception:
                    continue
        finally:
            with self._lock:
                self._retry_active.discard(pair_id)

    def confirm(self, pair_id: str) -> Dict[str, Any]:
        if not isinstance(pair_id, str) or not pair_id:
            raise HiveError("bad_request", "缺少 pair_id")
        with self._lock:
            if pair_id in self._pending:
                return self.confirm_pending(pair_id)
            if pair_id not in self._outgoing:
                raise HiveError("not_found", "配对请求不存在")
        return self._attempt_accept(pair_id, allow_spawn=True)

    def deny(self, pair_id: str) -> Dict[str, Any]:
        if not isinstance(pair_id, str) or not pair_id:
            raise HiveError("bad_request", "缺少 pair_id")
        to_cancel: Optional[Tuple[str, int, Optional[str]]] = None
        with self._lock:
            pend = self._pending.pop(pair_id, None)
            if pend is not None:
                self._used_add(pair_id)
            out = self._outgoing.get(pair_id)
            if out is not None:
                if out.get("state") == "awaiting_confirm":
                    out["state"] = "cancelled"
                    to_cancel = (out["pair_host"], int(out["pair_port"]),
                                 out["peer"]["key_fingerprint"])
                elif out.get("state") == "trusted":
                    return {"denied": True, "state": "trusted"}
        if to_cancel is not None:
            try:
                hive_client.pair_cancel(to_cancel[0], to_cancel[1], {"pair_id": pair_id},
                                        expected_fingerprint=to_cancel[2], timeout=2.0)
            except Exception:
                pass
        return {"denied": True}

    # ---------- 管理页状态 ----------
    def state(self) -> Dict[str, Any]:
        self._expire_if_needed()
        now = self.now_fn()
        with self._lock:
            w = self._window
            is_open = bool(w and now < int(w["expires_at"]))
            pending = []
            if is_open:
                for pid, p in self._pending.items():
                    if now >= int(p.get("expires_at", 0)):
                        continue
                    pending.append({
                        "pair_id": pid,
                        "peer": {
                            "node_id": p["a"]["node_id"],
                            "name": p["a"]["name"],
                            "key_fingerprint": p["a"]["key_fingerprint"],
                        },
                        "sas": p["sas"],
                        "role": "target",
                    })
            outgoing = []
            for pid, out in self._outgoing.items():
                if out.get("state") == "awaiting_confirm" and now >= int(out.get("expires_at", 0)):
                    out["state"] = "expired"
                outgoing.append(self._out_public(out))
            outgoing = outgoing[-20:]
            return {
                "window_open": is_open,
                "code": w["code"] if is_open else None,
                "pair_port": int(w["pair_port"]) if is_open else None,
                "expires_at": int(w["expires_at"]) if is_open else None,
                "pending": pending,
                "outgoing": outgoing,
            }