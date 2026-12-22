# -*- coding: utf-8 -*-
"""HiveLink 主服务：mTLS HTTPS 主端口、连接表、撤销、table/sync、后台同步与状态聚合。"""
from __future__ import annotations

import collections
import copy
import json
import shutil
import socket
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from . import (
    PROTO,
    STATEMENT_TTL_MS,
)
from . import caps as caps_mod
from . import client as hive_client
from .discovery import Discovery
from .identity import (
    Identity,
    display_fingerprint,
    fingerprint_from_cert_der,
    load_or_create_identity,
)
from .pairing import PairingManager
from .store import AuditLog, CounterStore, NodeStore, TrustStore, resolve_data_dir
from .table import NodeTable, sign_statement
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


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class ConnectionRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._items: Dict[int, Dict[str, Any]] = {}

    def register(self, node_id: str, sock: Any, direction: str = "inbound", owner: Any = None) -> None:
        with self._lock:
            self._items[id(sock)] = {
                "sock": sock,
                "node_id": node_id,
                "direction": direction,
                "owner": owner,
                "created_mono": time.monotonic(),
                "last_mono": time.monotonic(),
            }

    def touch(self, sock: Any) -> None:
        with self._lock:
            item = self._items.get(id(sock))
            if item:
                item["last_mono"] = time.monotonic()

    def unregister_socket(self, sock: Any) -> None:
        with self._lock:
            self._items.pop(id(sock), None)

    def count_for(self, node_id: str) -> int:
        with self._lock:
            return sum(1 for v in self._items.values() if v["node_id"] == node_id)

    def close_peer(self, node_id: str, exclude: Any = None) -> int:
        with self._lock:
            socks = [v["sock"] for v in self._items.values()
                     if v["node_id"] == node_id and v["sock"] is not exclude]
            for sock in socks:
                self._items.pop(id(sock), None)
        closed = 0
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            closed += 1
        return closed

    def close_all(self) -> None:
        with self._lock:
            socks = [v["sock"] for v in self._items.values()]
            self._items.clear()
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass


class IdempotencyCache:
    def __init__(self, ttl_s: float = 600.0, max_items: int = 512):
        self.ttl_s = float(ttl_s)
        self.max_items = int(max_items)
        self._lock = threading.Lock()
        self._items: "collections.OrderedDict[str, Tuple[float, Dict[str, Any]]]" = collections.OrderedDict()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            pair = self._items.get(key)
            if not pair:
                return None
            ts, obj = pair
            if now - ts > self.ttl_s:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return copy.deepcopy(obj)

    def put(self, key: str, obj: Dict[str, Any]) -> None:
        with self._lock:
            self._items[key] = (time.monotonic(), copy.deepcopy(obj))
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)


class HiveHTTPHandler(TLSHandlerMixin, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- 基础收发 ----------
    def log_message(self, fmt: str, *args: Any) -> None:
        svc = getattr(self.server, "service", None)
        if svc:
            try:
                status = args[1] if len(args) > 1 else ""
                svc.log(f"[hive-http] {self.command} {urlsplit(self.path).path} {status}")
            except Exception:
                pass

    def _send_json(self, status: int, obj: Dict[str, Any], close: bool = False) -> None:
        data = json_bytes(obj)
        will_close = bool(close or getattr(self, "close_connection", False))
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close" if will_close else "keep-alive")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except Exception as exc:
            will_close = True
            svc = getattr(self.server, "service", None)
            if svc is not None:
                try:
                    svc.log(f"[hive-http] 响应写出失败: {type(exc).__name__}")
                except Exception:
                    pass
        if will_close:
            self.close_connection = True

    def _send_error(self, exc: HiveError, message_id: Optional[str] = None, close: bool = False) -> None:
        self._send_json(exc.status, error_envelope(exc.code, exc.message, exc.retryable, message_id), close=close)

    def _read_body(self) -> Any:
        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            length = 0
        else:
            try:
                length = int(length_hdr)
            except ValueError as exc:
                raise HiveError("bad_request", "非法 Content-Length") from exc
        if length < 0 or length > MAX_HTTP_BODY:
            raise HiveError("bad_request", "请求体过大")
        raw = self.rfile.read(length) if length else b""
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

    # ---------- 连接生命周期 ----------
    def handle(self) -> None:
        if not getattr(self, "_hive_tls_ok", False):
            return
        svc = self.server.service
        peer = self._hive_peer
        self._peer_id = peer["node_id"]
        self._connected_mono = time.monotonic()
        svc.connections.register(self._peer_id, self.connection, direction="inbound")
        try:
            super().handle()
        finally:
            svc.connections.unregister_socket(self.connection)

    def _check_auth(self) -> Dict[str, Any]:
        svc = self.server.service
        peer = self._hive_peer
        rec = svc.trust_store.get(self._peer_id)
        if not rec or rec.get("trust_status") != "trusted":
            raise HiveError("forbidden", "对端信任已撤销或不存在")
        if rec.get("key_fingerprint") != peer.get("key_fingerprint"):
            raise HiveError("forbidden", "TLS 证书身份与信任记录不一致")
        if time.monotonic() - self._connected_mono > 4 * 3600:
            raise HiveError("unauthorized", "会话超过 4 小时，需要重新握手")
        svc.connections.touch(self.connection)
        svc.record_peer_traffic(self._peer_id, self.client_address[0])
        return rec

    def _extract_envelope(self, raw: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
        body, meta = unwrap_envelope(raw)
        mid = meta.get("message_id")
        if mid is not None and not isinstance(mid, str):
            mid = None
        return body, mid

    # ---------- HTTP 方法 ----------
    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        svc = self.server.service
        path = urlsplit(self.path).path
        try:
            self._check_auth()
        except HiveError as exc:
            self._send_error(exc, close=True)
            return

        try:
            if path in ("/hive/v0/ops", "/hive/v0/key/rotate"):
                raise HiveError("not_found", "v0 不提供该接口")
            if path.startswith("/hive/v0/pair"):
                raise HiveError("not_found", "配对接口只在配对端口监听")

            if method == "GET":
                if path == "/hive/v0/whoami":
                    self._send_json(200, envelope(svc.whoami_body()))
                elif path == "/hive/v0/ping":
                    self._send_json(200, envelope({"ok": True, "ts": now_ms(),
                                                   "node_status": svc.node_status}))
                elif path == "/hive/v0/caps":
                    self._send_json(200, envelope(svc.caps_snapshot()))
                elif path == "/hive/v0/table":
                    nodes_view = svc.get_nodes_view()
                    body = {
                        "nodes": nodes_view,
                        "table": nodes_view,
                        "seen": svc.table.seen_map(svc.own_counter()),
                        "updated_at": now_ms(),
                    }
                    self._send_json(200, envelope(body))
                else:
                    raise HiveError("not_found", "接口不存在")
                return

            if method == "POST":
                if path == "/hive/v0/table/sync":
                    raw = self._read_body()
                    body, mid = self._extract_envelope(raw)
                    cache_key = None
                    if mid:
                        cache_key = f"{self._peer_id}:{path}:{mid}"
                        cached = svc.idempotency.get(cache_key)
                        if cached is not None:
                            self._send_json(200, cached)
                            return
                    result = svc.handle_table_sync(self._peer_id, body)
                    resp = envelope(result)
                    if cache_key:
                        svc.idempotency.put(cache_key, resp)
                    self._send_json(200, resp)
                    return
                if path == "/hive/v0/bye":
                    raw = self._read_body()
                    body, mid = self._extract_envelope(raw)
                    result = svc.handle_bye(self._peer_id, body)
                    self._send_json(200, envelope(result), close=True)
                    return
                if path == "/hive/v0/revoke":
                    raw = self._read_body()
                    body, mid = self._extract_envelope(raw)
                    result = svc.handle_revoke_received(self._peer_id, body, exclude_conn=self.connection)
                    self._send_json(200, envelope(result), close=True)
                    return
                raise HiveError("not_found", "接口不存在")

            raise HiveError("not_found", "接口不存在")
        except HiveError as exc:
            close = method == "POST" or exc.status in (401, 403)
            self._send_error(exc, close=close)
        except Exception as exc:
            svc.log(f"[hive-http] 处理异常 {type(exc).__name__}")
            self._send_error(HiveError("internal", "服务内部错误"), close=True)


class HiveHTTPServer(TLSThreadingHTTPServer):
    def __init__(self, server_address, service: "HiveService"):
        self.service = service
        super().__init__(
            server_address,
            HiveHTTPHandler,
            context_provider=service.get_server_ssl_context,
            authenticator=service.authenticate_tls_socket,
            handshake_timeout=5.0,
            error_logger=service.log,
        )


class HiveService:
    def __init__(self, root: Path, data_dir: Optional[str] = None,
                 name: Optional[str] = None, port: int = 8940, admin_port: int = 8941,
                 discovery_port: int = 8931, pair_port: int = 0,
                 log: Optional[Callable[[str], None]] = None,
                 now_fn: Callable[[], int] = now_ms,
                 caps_revision: int = 1):
        self.root = Path(root).resolve()
        self.log = log or (lambda _m: None)
        self.now_fn = now_fn
        if isinstance(caps_revision, bool) or not isinstance(caps_revision, int) or caps_revision < 1:
            raise ValueError("caps_revision 必须是 >= 1 的整数")
        self.caps_revision = int(caps_revision)
        self.port = int(port)
        self.admin_port = int(admin_port)
        self.discovery_port = int(discovery_port)
        self.data_dir = resolve_data_dir(self.root, data_dir, log=log)
        self.identity: Identity = load_or_create_identity(self.data_dir, name_override=name, log=self.log)
        self.audit = AuditLog(self.data_dir)
        self.trust_store = TrustStore(self.data_dir, log=self.log)
        self.node_store = NodeStore(self.data_dir)
        self.counter = CounterStore(self.data_dir, node_id=self.identity.node_id, log=self.log)
        self.caps = caps_mod.build_caps(self.caps_revision)
        self.node_status = "restarting"
        self.status_since = now_ms()
        self.signing_halted = False
        self._sign_lock = threading.RLock()
        self._own_statement: Optional[Dict[str, Any]] = None
        self.table = NodeTable(self.identity.node_id, self.node_store, self.trust_store,
                               audit=self.audit, log=self.log, now_fn=now_fn)
        self.connections = ConnectionRegistry()
        self.idempotency = IdempotencyCache()
        self._tls_lock = threading.RLock()
        self._server_ctx: Optional[ssl.SSLContext] = None
        self.rebuild_tls_context()
        self.pairing = PairingManager(self, preferred_pair_port=pair_port, log=self.log, now_fn=now_fn)
        self.discovery = Discovery(
            self.identity.node_id,
            self.announce_fields,
            self.discovery_port,
            log=self.log,
            now_fn=self.now_fn,
        )
        self._main_server: Optional[HiveHTTPServer] = None
        self._main_thread: Optional[threading.Thread] = None
        self._sync_stop = threading.Event()
        self._sync_thread: Optional[threading.Thread] = None
        self._peer_since: Dict[str, Dict[str, int]] = {}
        self._peer_sync_state: Dict[str, Dict[str, Any]] = {}
        self._sync_lock = threading.RLock()
        self._caps_stop = threading.Event()
        self._caps_thread: Optional[threading.Thread] = None
        self._caps_lock = threading.RLock()
        self._caps_retry: Dict[str, Dict[str, Any]] = {}

        # 完成初始化自检：restarting -> ready，并签发初始声明。
        self.node_status = "ready"
        self.status_since = now_ms()
        self.get_own_statement(force_new=True)

    # ---------- 身份 / 状态 ----------
    @property
    def node_id(self) -> str:
        return self.identity.node_id

    def caps_snapshot(self) -> Dict[str, Any]:
        body = copy.deepcopy(self.caps)
        body["caps_digest"] = caps_mod.compute_caps_digest(body)
        return body

    def storage_free_bytes(self) -> int:
        try:
            return int(shutil.disk_usage(str(self.data_dir)).free)
        except Exception:
            return 0

    def status_object(self) -> Dict[str, Any]:
        return {
            "node_status": self.node_status,
            "since": int(self.status_since),
            "battery": None,
            "temperature_c": None,
            "storage_free_bytes": self.storage_free_bytes(),
            "busy": False,
            "pause_reason": "counter_rollback" if self.signing_halted else None,
        }

    def whoami_body(self) -> Dict[str, Any]:
        ident = self.identity
        caps = self.caps_snapshot()
        return {
            "node_id": ident.node_id,
            "boot_id": ident.boot_id,
            "proto": PROTO,
            "name": ident.name,
            "key_version": ident.key_version,
            "key_fingerprint": ident.key_fingerprint,
            "identity_public_key": ident.identity_public_key,
            "key_storage": ident.key_storage,
            "created_at": ident.created_at,
            "node_status": self.node_status,
            "status": self.status_object(),
            "caps_schema_version": caps["caps_schema_version"],
            "caps_revision": caps["caps_revision"],
            "caps_digest": caps["caps_digest"],
        }

    # ---------- 自身声明 / counter ----------
    def own_counter(self) -> int:
        if self._own_statement is not None:
            c = self._own_statement.get("counter")
            if _is_int(c):
                return int(c)
        return int(self.counter.current)

    def get_own_statement(self, force_new: bool = False) -> Optional[Dict[str, Any]]:
        if self.signing_halted:
            return None
        with self._sign_lock:
            if self.signing_halted:
                return None
            now = self.now_fn()
            stmt = self._own_statement
            needs_new = force_new or stmt is None
            if stmt is not None:
                if stmt.get("node_status") != self.node_status:
                    needs_new = True
                if stmt.get("name") != self.identity.name:
                    needs_new = True
                exp = stmt.get("expires_at")
                if not _is_int(exp) or exp - now < 60_000:
                    needs_new = True
                if stmt.get("caps_digest") != self.caps.get("caps_digest"):
                    needs_new = True
            if needs_new:
                # 先持久化新 counter，再签名（CounterStore.next 内部已 fsync）。
                counter = self.counter.next()
                self._own_statement = sign_statement(
                    self.identity, self.caps, self.identity.boot_id,
                    self.node_status, counter,
                )
            return copy.deepcopy(self._own_statement)

    def observe_seen(self, peer_id: str, seen: Any) -> bool:
        """对端 table/sync 响应的 seen 中若自己的 counter 大于本机 -> 回滚保护。"""
        if not isinstance(seen, dict):
            return False
        remote = seen.get(self.identity.node_id)
        if not _is_int(remote):
            return False
        if int(remote) <= int(self.counter.current):
            return False
        with self._sign_lock:
            if self.signing_halted:
                return True
            self.signing_halted = True
            self.node_status = "maintenance"
            self.status_since = self.now_fn()
            self.audit.write("counter_rollback", peer_node_id=peer_id,
                             local_counter=self.counter.current,
                             seen_counter=int(remote))
            self.log(f"[hive] 检测到 counter 回滚：对端记录 {remote} > 本机 {self.counter.current}，"
                     f"停止签名并进入 maintenance")
        return True

    # ---------- TLS ----------
    def rebuild_tls_context(self) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(certfile=str(self.identity.cert_path),
                            keyfile=str(self.identity.key_path))
        ctx.verify_mode = ssl.CERT_REQUIRED
        pems = self.trust_store.trusted_cert_pems()
        if pems:
            ctx.load_verify_locations(cadata="".join(pems))
        with self._tls_lock:
            self._server_ctx = ctx

    def get_server_ssl_context(self) -> ssl.SSLContext:
        with self._tls_lock:
            if self._server_ctx is None:
                raise HiveError("unavailable", "TLS 上下文未就绪")
            return self._server_ctx

    def authenticate_tls_socket(self, tls_sock: Any) -> Optional[Dict[str, Any]]:
        try:
            der = tls_sock.getpeercert(binary_form=True)
        except Exception:
            return None
        if not der:
            return None
        try:
            fp = fingerprint_from_cert_der(der)
        except Exception:
            return None
        rec = self.trust_store.find_trusted_by_fingerprint(fp)
        if not rec:
            return None
        return {
            "node_id": rec.get("peer_node_id"),
            "key_fingerprint": fp,
            "trust_record": rec,
            "cert_der": der,
        }

    def on_pairing_changed(self) -> None:
        self.discovery.announce_now()

    def on_trust_changed(self) -> None:
        self.rebuild_tls_context()
        with self._sync_lock:
            for rec in self.trust_store.list_trusted():
                st = self._peer_sync_state.setdefault(rec["peer_node_id"], {"next": 0.0, "backoff": 1.0})
                if rec["peer_node_id"] not in self._peer_since:
                    st["next"] = 0.0

    # ---------- 发现广播字段 ----------
    def announce_fields(self) -> Dict[str, Any]:
        w = self.pairing.state() if hasattr(self, "pairing") else {}
        caps = self.caps_snapshot()
        fields = {
            "node_id": self.identity.node_id,
            "boot_id": self.identity.boot_id,
            "name": self.identity.name,
            "port": self.port,
            "pairing": bool(w.get("window_open")) if isinstance(w, dict) else False,
            "caps_schema_version": caps["caps_schema_version"],
            "caps_revision": caps["caps_revision"],
            "caps_digest": caps["caps_digest"],
            "ts": now_ms(),
        }
        if fields["pairing"]:
            fields["pair_port"] = w.get("pair_port")
        return fields

    # ---------- 节点表 / 同步 ----------
    def record_peer_traffic(self, peer_id: str, remote_addr: Optional[str] = None) -> None:
        self.table.record_peer_traffic(peer_id, now=self.now_fn(), remote_addr=remote_addr)

    def _resolve_peer_endpoint(self, peer_id: str,
                               rec: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Optional[int]]:
        rec = rec or self.trust_store.get(peer_id)
        if not rec or rec.get("trust_status") != "trusted":
            return None, None
        host = rec.get("peer_address")
        port = rec.get("peer_port")
        if not host or not port:
            try:
                for d in self.discovery.get_discovered():
                    if d.get("node_id") == peer_id and d.get("address") and d.get("port"):
                        host = d.get("address")
                        port = d.get("port")
                        try:
                            self.trust_store.update_hints(peer_id, address=str(host), port=int(port))
                        except Exception:
                            pass
                        break
            except Exception:
                pass
        if not host or not port:
            return None, None
        try:
            port_i = int(port)
        except Exception:
            return None, None
        if not (1 <= port_i <= 65535):
            return None, None
        return str(host), port_i

    def _caps_fail(self, peer_id: str, target: Dict[str, Any], reason: str) -> None:
        now_mono = time.monotonic()
        with self._caps_lock:
            st = self._caps_retry.setdefault(peer_id, {"next": 0.0, "backoff": 2.0, "revision": None})
            backoff = float(st.get("backoff", 2.0))
            if backoff < 2.0:
                backoff = 2.0
            st["next"] = now_mono + backoff
            if backoff <= 2.0:
                st["backoff"] = 5.0
            elif backoff <= 5.0:
                st["backoff"] = 10.0
            else:
                st["backoff"] = 30.0
            st["revision"] = target.get("revision")
        self.log(f"[hive] 能力表取回失败（保留旧值，稍后重试）：{peer_id[:8]} "
                 f"revision={target.get('revision')} {reason}")
        try:
            self.audit.write("caps_fetch_failed", origin_node_id=peer_id,
                             revision=target.get("revision"), reason=str(reason)[:240])
        except Exception:
            pass

    def _fetch_and_merge_caps(self, peer_id: str, rec: Dict[str, Any], target: Dict[str, Any]) -> None:
        host, port = self._resolve_peer_endpoint(peer_id, rec)
        if not host or not port:
            self._caps_fail(peer_id, target, "no_endpoint")
            return
        try:
            with hive_client.HiveClient(self.identity, rec, host, port,
                                        timeout=1.5, registry=self.connections) as cli:
                who = cli.whoami()
                if not isinstance(who, dict) or who.get("node_id") != peer_id:
                    raise HiveError("forbidden", "identity_mismatch")
                fetched = cli.caps()
        except Exception as exc:
            self._caps_fail(peer_id, target, f"{type(exc).__name__}: {exc}")
            return
        cur = self.table.pending_caps(peer_id)
        if not cur:
            return
        if (cur.get("revision") != target.get("revision")
                or cur.get("digest") != target.get("digest")
                or cur.get("schema_version") != target.get("schema_version")):
            # 取回期间声明已更新：丢弃旧结果，下一轮按新目标重取。
            with self._caps_lock:
                st = self._caps_retry.setdefault(peer_id, {"next": 0.0, "backoff": 2.0, "revision": None})
                st["next"] = 0.0
                st["backoff"] = 2.0
                st["revision"] = cur.get("revision")
            return
        status, _detail = self.table.apply_caps(peer_id, fetched, expected=target)
        with self._caps_lock:
            st = self._caps_retry.setdefault(peer_id, {"next": 0.0, "backoff": 2.0, "revision": None})
            st["next"] = 0.0
            st["backoff"] = 2.0
            st["revision"] = None
        if status == "conflict":
            self.log(f"[hive] 能力表冲突（不更新、不选边）：{peer_id[:8]} revision={target.get('revision')}")
        elif status not in ("updated", "stale"):
            self._caps_fail(peer_id, target, f"apply_caps={status}")

    def _caps_loop(self) -> None:
        while not self._caps_stop.wait(0.25):
            try:
                trusted = self.trust_store.list_trusted()
            except Exception:
                continue
            for rec in trusted:
                peer_id = rec.get("peer_node_id")
                if not isinstance(peer_id, str) or not peer_id:
                    continue
                try:
                    target = self.table.pending_caps(peer_id)
                except Exception:
                    target = None
                if not target:
                    continue
                now_mono = time.monotonic()
                with self._caps_lock:
                    st = self._caps_retry.setdefault(peer_id, {"next": 0.0, "backoff": 2.0, "revision": None})
                    if st.get("revision") != target.get("revision"):
                        st["revision"] = target.get("revision")
                        st["next"] = 0.0
                        st["backoff"] = 2.0
                    if now_mono < float(st.get("next", 0.0)):
                        continue
                self._fetch_and_merge_caps(peer_id, rec, target)

    def _outgoing_for_peer(self, peer_id: str, since: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        now = self.now_fn()
        since_map: Dict[str, int] = {}
        if isinstance(since, dict):
            for k, v in since.items():
                if isinstance(k, str) and _is_int(v):
                    since_map[k] = int(v)
        out: List[Dict[str, Any]] = []
        own = self.get_own_statement()
        if own is not None:
            own_c = int(own.get("counter", 0))
            if own_c > since_map.get(self.identity.node_id, -1):
                out.append({
                    "statement": own,
                    "relayed_by": self.identity.node_id,
                    "hops": 0,
                    "observed_at": now,
                    "source_node_id": self.identity.node_id,
                })
        for row in self.table.store.all_rows():
            origin = row.get("node_id")
            if not origin or origin == self.identity.node_id or origin == peer_id:
                continue
            # 不向来源回发：该声明若正是这个 peer 告诉我的，就不再发回给它。
            if row.get("last_statement_received_from") == peer_id:
                continue
            counter = row.get("accepted_counter")
            if not _is_int(counter):
                continue
            if int(counter) <= since_map.get(origin, -1):
                continue
            local_expiry = row.get("local_expiry")
            if local_expiry is not None and now >= int(local_expiry):
                continue
            old_hops = row.get("last_statement_hops")
            if not _is_int(old_hops):
                old_hops = 0
            if old_hops >= 2:
                continue  # 收到 hops=2 不再转发
            stmt = row.get("statement")
            if not isinstance(stmt, dict):
                continue
            out.append({
                "statement": copy.deepcopy(stmt),
                "relayed_by": self.identity.node_id,
                "hops": max(1, min(2, int(old_hops) + 1)),
                "observed_at": now,
                "source_node_id": row.get("last_statement_received_from") or self.identity.node_id,
            })
        return out

    def handle_table_sync(self, peer_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise HiveError("bad_request", "table/sync body 必须是对象")
        since = body.get("since", {})
        if since is not None and not isinstance(since, dict):
            raise HiveError("bad_request", "since 必须是对象")
        statements = body.get("statements", [])
        if statements is None:
            statements = []
        if not isinstance(statements, list):
            raise HiveError("bad_request", "statements 必须是数组")
        if len(statements) > 500:
            raise HiveError("bad_request", "单次 statements 过多")
        self.record_peer_traffic(peer_id, None)
        for env in statements:
            if not isinstance(env, dict):
                continue
            hops = env.get("hops")
            if _is_int(hops) and hops > 2:
                continue  # 不接收、不转发
            self.table.merge_envelope(env, direct_peer_id=peer_id, now=self.now_fn())
        # bye 保护窗内仍可合并声明，但不得让该邻居或经它的中继行翻回 up。
        if self.table.is_bye_suppressed(peer_id, self.now_fn()):
            self.table.mark_relay_down(peer_id)
        # 如果请求方额外夹带 seen（非标准扩展），也做回滚保护。
        if isinstance(body.get("seen"), dict):
            self.observe_seen(peer_id, body.get("seen"))
        outgoing = self._outgoing_for_peer(peer_id, since if isinstance(since, dict) else {})
        resp = {
            "statements": outgoing,
            "seen": self.table.seen_map(self.own_counter()),
        }
        return resp

    def table_sync_with_peer(self, peer_id: str, timeout: float = 2.0) -> bool:
        rec = self.trust_store.get(peer_id)
        if not rec or rec.get("trust_status") != "trusted":
            return False
        host = rec.get("peer_address")
        port = rec.get("peer_port")
        if not host or not port:
            for d in self.discovery.get_discovered():
                if d.get("node_id") == peer_id:
                    host, port = d.get("address"), d.get("port")
                    if host and port:
                        self.trust_store.update_hints(peer_id, address=host, port=int(port))
                    break
        if not host or not port:
            return False
        with self._sync_lock:
            since = copy.deepcopy(self._peer_since.get(peer_id, {}))
        outgoing = self._outgoing_for_peer(peer_id, since)
        started_ms = self.now_fn()
        try:
            with hive_client.HiveClient(self.identity, rec, str(host), int(port),
                                        timeout=timeout, registry=self.connections) as cli:
                # 应用层复核：whoami.node_id 必须与 TLS 证书对应的信任记录一致。
                who = cli.whoami()
                if not isinstance(who, dict) or who.get("node_id") != peer_id:
                    raise HiveError("forbidden", "identity_mismatch")
                resp = cli.table_sync(since, outgoing)
        except Exception:
            return False
        if not isinstance(resp, dict):
            return False
        # bye 保护窗内丢弃迟到的同步响应，避免把刚置 down 的链路/中继行翻回 up。
        if self.table.is_bye_suppressed(peer_id, self.now_fn()):
            return False
        # 若同步请求进行期间收到了该邻居的 bye/link_down，丢弃这次迟到的响应，避免把刚置 down 的链路/中继行翻回 up。
        try:
            cur = self.node_store.get(peer_id)
            if cur and _is_int(cur.get("link_down_at")) and int(cur["link_down_at"]) >= started_ms:
                return False
        except Exception:
            pass
        # 出站同步成功本身也是一次已认证流量；必须在 merge_envelope 把本邻居行置 up 之前
        # 调用 record_peer_traffic，否则会漏掉「非 up → up」的中继恢复重算。
        self.record_peer_traffic(peer_id, None)
        seen = resp.get("seen")
        if isinstance(seen, dict):
            self.observe_seen(peer_id, seen)
            with self._sync_lock:
                self._peer_since[peer_id] = {k: int(v) for k, v in seen.items()
                                             if isinstance(k, str) and _is_int(v)}
        statements = resp.get("statements")
        if isinstance(statements, list):
            for env in statements:
                if not isinstance(env, dict):
                    continue
                hops = env.get("hops")
                if _is_int(hops) and hops > 2:
                    continue
                self.table.merge_envelope(env, direct_peer_id=peer_id, now=self.now_fn())
        return True

    def _sync_loop(self) -> None:
        while not self._sync_stop.wait(0.5):
            if self.signing_halted:
                continue
            now_mono = time.monotonic()
            for rec in self.trust_store.list_trusted():
                peer_id = rec.get("peer_node_id")
                if not peer_id:
                    continue
                with self._sync_lock:
                    state = self._peer_sync_state.setdefault(peer_id, {"next": 0.0, "backoff": 1.0})
                if now_mono < float(state.get("next", 0.0)):
                    continue
                ok = False
                try:
                    ok = self.table_sync_with_peer(peer_id, timeout=2.0)
                except Exception:
                    ok = False
                with self._sync_lock:
                    state = self._peer_sync_state.setdefault(peer_id, {"next": 0.0, "backoff": 1.0})
                    if ok:
                        state["backoff"] = 1.0
                        state["next"] = time.monotonic() + 2.0
                    else:
                        backoff = float(state.get("backoff", 1.0))
                        state["next"] = time.monotonic() + backoff
                        state["backoff"] = min(30.0, max(2.0, backoff * 2.0))

    def get_nodes_view(self, now: Optional[int] = None) -> List[Dict[str, Any]]:
        now_val = self.now_fn() if now is None else int(now)
        try:
            self.table.update_addrs_from_discovery(self.discovery.get_discovered(now=now_val))
        except Exception:
            pass
        peers = self.table.effective_rows(now=now_val)
        seen_ids = {r.get("node_id") for r in peers}
        # 已配对但尚未收到声明/流量的对端也显示一行，避免界面空白。
        for rec in self.trust_store.list_records():
            nid = rec.get("peer_node_id")
            if not nid or nid in seen_ids or nid == self.identity.node_id:
                continue
            addrs = []
            if rec.get("peer_address"):
                addrs.append(f"{rec['peer_address']}:{rec['peer_port']}" if rec.get("peer_port") else rec["peer_address"])
            peers.append({
                "node_id": nid,
                "name": rec.get("peer_name") or nid[:8],
                "addrs": addrs,
                "trust": rec.get("trust_status", "unknown"),
                "trust_status": rec.get("trust_status", "unknown"),
                "signature_valid": None,
                "identity_verified": bool(rec.get("trust_status") == "trusted"),
                "node_status": "unknown",
                "link_status": "unknown",
                "session_status": "none",
                "source": {"kind": "direct", "hops": 0},
                "statement": None,
                "observed_at": int(rec.get("paired_at") or now_val),
                "local_expiry": None,
                "local_ttl": None,
                "accepted_counter": None,
                "conflict": False,
                "caps_revision": None,
                "caps_digest": None,
                "caps_schema_version": None,
                "caps_conflict": False,
                "caps_verified_revision": None,
                "caps_verified_digest": None,
                "caps_verified_schema_version": None,
            })
        own_stmt = self.get_own_statement() if not self.signing_halted else None
        own_caps = self.caps_snapshot()
        own_row = {
            "node_id": self.identity.node_id,
            "name": self.identity.name,
            "addrs": [],
            "trust": "trusted",
            "trust_status": "trusted",
            "signature_valid": bool(own_stmt),
            "identity_verified": True,
            "node_status": self.node_status,
            "link_status": "up",
            "session_status": "active",
            "source": {"kind": "local", "hops": 0},
            "statement": own_stmt,
            "observed_at": now_val,
            "local_expiry": own_stmt.get("expires_at") if own_stmt else None,
            "local_ttl": STATEMENT_TTL_MS if own_stmt else None,
            "accepted_counter": own_stmt.get("counter") if own_stmt else self.counter.current,
            "conflict": False,
            "caps_revision": own_caps.get("caps_revision"),
            "caps_digest": own_caps.get("caps_digest"),
            "caps_schema_version": own_caps.get("caps_schema_version"),
            "caps_conflict": False,
            "caps_verified_revision": own_caps.get("caps_revision"),
            "caps_verified_digest": own_caps.get("caps_digest"),
            "caps_verified_schema_version": own_caps.get("caps_schema_version"),
            "is_self": True,
        }
        peers.sort(key=lambda r: r.get("node_id") or "")
        return [own_row] + peers

    # ---------- bye / revoke ----------
    def handle_bye(self, peer_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        # bye 后进入短保护窗：迟到/在途已认证请求和同步响应不得把链路/中继行翻回 up。
        self.table.record_link_down(peer_id, now=self.now_fn(), reason="bye")
        # 给界面/调用方一个观察 down 的窗口；之后后台重连退避 2 秒再试。
        with self._sync_lock:
            st = self._peer_sync_state.setdefault(peer_id, {"next": 0.0, "backoff": 1.0})
            st["next"] = time.monotonic() + 2.0
            st["backoff"] = 2.0
        return {"ok": True, "ts": now_ms()}

    def handle_revoke_received(self, peer_id: str, body: Dict[str, Any],
                               exclude_conn: Any = None) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise HiveError("bad_request", "revoke body 必须是对象")
        target = body.get("target_node_id")
        if target is not None and not isinstance(target, str):
            raise HiveError("bad_request", "target_node_id 不合法")
        if target is not None and target not in (self.identity.node_id, peer_id):
            raise HiveError("bad_request", "target_node_id 不匹配")
        rec = self.trust_store.get(peer_id)
        if rec and rec.get("trust_status") == "trusted":
            self.trust_store.mark_revoked(peer_id, reason="peer_revoke", revoked_at=self.now_fn())
            self.audit.write("revoke_received", peer_node_id=peer_id, target_node_id=target)
        else:
            self.audit.write("revoke_received_noop", peer_node_id=peer_id, target_node_id=target)
        self.rebuild_tls_context()
        self.connections.close_peer(peer_id, exclude=exclude_conn)
        self.table.record_link_down(peer_id, now=self.now_fn())
        return {"ok": True, "revoked": peer_id}

    def revoke_trust(self, node_id: str, notify: bool = True) -> Dict[str, Any]:
        if not isinstance(node_id, str) or not node_id:
            raise HiveError("bad_request", "缺少 node_id")
        rec = self.trust_store.get(node_id)
        if rec is None:
            raise HiveError("not_found", "信任记录不存在")
        if rec.get("trust_status") != "trusted":
            self.connections.close_peer(node_id)
            self.rebuild_tls_context()
            return {"revoked": True, "node_id": node_id, "notified": False, "already_revoked": True}

        # 1) 先用仍有效的信任尽力通知对端（先通知，再本地撤销）。
        notified = False
        if notify:
            host = rec.get("peer_address")
            port = rec.get("peer_port")
            if not host or not port:
                for d in self.discovery.get_discovered():
                    if d.get("node_id") == node_id:
                        host, port = d.get("address"), d.get("port")
                        break
            if host and port:
                try:
                    with hive_client.HiveClient(self.identity, rec, str(host), int(port),
                                                timeout=2.0, registry=self.connections) as cli:
                        # target_node_id 指收件人自己（由对端按发送者对称撤销）
                        cli.revoke(node_id)
                    notified = True
                except Exception as exc:
                    self.log(f"[hive] 撤销通知发送失败（不影响本地撤销）：{type(exc).__name__}")

        # 2) 本地信任标 revoked 并写审计。
        self.trust_store.mark_revoked(node_id, reason="user_revoke", revoked_at=self.now_fn())
        self.audit.write("revoke", peer_node_id=node_id, notified=notified)

        # 3) 立刻断开所有与该 node_id 的活动连接（同连接下一个请求随即失败）。
        self.connections.close_peer(node_id)

        # 4) 重建 TLS 信任表，新连接握手失败。
        self.rebuild_tls_context()

        self.table.record_link_down(node_id, now=self.now_fn())
        return {"revoked": True, "node_id": node_id, "notified": notified}

    # ---------- 管理状态 / 配对入口 ----------
    def open_pair_window(self, ttl_s: Any = None) -> Dict[str, Any]:
        return self.pairing.open_window(ttl_s)

    def close_pair_window(self) -> Dict[str, Any]:
        return self.pairing.close_window()

    def pair_start(self, address: str, code: Any) -> Dict[str, Any]:
        return self.pairing.start_outgoing(address, code)

    def pair_confirm(self, pair_id: str) -> Dict[str, Any]:
        return self.pairing.confirm(pair_id)

    def pair_deny(self, pair_id: str) -> Dict[str, Any]:
        return self.pairing.deny(pair_id)

    def get_admin_state(self) -> Dict[str, Any]:
        discovered = self.discovery.get_discovered()
        self.table.update_addrs_from_discovery(discovered)
        disc_out = [{
            "node_id": d["node_id"],
            "name": d["name"],
            "address": d["address"],
            "port": d["port"],
            "pairing": bool(d["pairing"]),
            "pair_port": d.get("pair_port"),
            "last_heard_ms": d["last_heard_ms"],
        } for d in discovered]
        ident = self.identity
        self_obj = {
            "node_id": ident.node_id,
            "name": ident.name,
            "key_version": ident.key_version,
            "key_fingerprint": ident.key_fingerprint,
            "key_fingerprint_display": display_fingerprint(ident.key_fingerprint),
            "node_status": self.node_status,
            "boot_id": ident.boot_id,
            "proto": PROTO,
            "port": self.port,
            "admin_port": self.admin_port,
            "discovery_port": self.discovery_port,
            "created_at": ident.created_at,
            "key_storage": ident.key_storage,
        }
        return {
            "self": self_obj,
            "discovered": disc_out,
            "trust": self.trust_store.to_api_list(),
            "nodes": self.get_nodes_view(),
            "pairing": self.pairing.state(),
        }

    # ---------- 服务启停 ----------
    def start_main_server(self) -> None:
        if self._main_server is not None:
            return
        srv = HiveHTTPServer(("0.0.0.0", self.port), self)
        if self.port == 0:
            self.port = int(srv.server_address[1])
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2},
                              name="hive-main-https", daemon=True)
        th.start()
        time.sleep(0.02)
        self._main_server = srv
        self._main_thread = th

    def stop_main_server(self) -> None:
        srv, th = self._main_server, self._main_thread
        self._main_server = None
        self._main_thread = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if th is not None:
            th.join(timeout=2.0)

    def start_network(self) -> None:
        self.rebuild_tls_context()
        self.start_main_server()
        self.discovery.start()
        self.pairing.start()
        if self._sync_thread is None or not self._sync_thread.is_alive():
            self._sync_stop.clear()
            self._sync_thread = threading.Thread(target=self._sync_loop, name="hive-sync", daemon=True)
            self._sync_thread.start()
        if self._caps_thread is None or not self._caps_thread.is_alive():
            self._caps_stop.clear()
            self._caps_thread = threading.Thread(target=self._caps_loop, name="hive-caps", daemon=True)
            self._caps_thread.start()
        self.discovery.announce_now()

    def _send_bye_to_trusted_peers(self) -> None:
        """停服前对每个已信任直连邻居尽力 POST /hive/v0/bye；短超时、失败忽略。"""
        try:
            trusted = self.trust_store.list_trusted()
        except Exception:
            return
        for rec in trusted:
            peer_id = rec.get("peer_node_id")
            if not isinstance(peer_id, str) or not peer_id:
                continue
            host, port = self._resolve_peer_endpoint(peer_id, rec)
            if not host or not port:
                continue
            try:
                with hive_client.HiveClient(self.identity, rec, host, port,
                                            timeout=1.0, registry=self.connections) as cli:
                    cli.bye("shutdown")
                self.log(f"[hive] 已向邻居发送 bye：{peer_id[:8]}")
            except Exception as exc:
                self.log(f"[hive] 停服 bye 发送失败（忽略）：{peer_id[:8]} {type(exc).__name__}")

    def stop_network(self) -> None:
        self._sync_stop.set()
        if self._sync_thread:
            self._sync_thread.join(timeout=2.0)
        self._caps_stop.set()
        if self._caps_thread:
            self._caps_thread.join(timeout=2.0)
        # 先尽力告别，再关闭主端口/连接（bye 只影响当前连接）。
        self._send_bye_to_trusted_peers()
        try:
            self.pairing.stop()
        except Exception:
            pass
        try:
            self.discovery.stop()
        except Exception:
            pass
        self.stop_main_server()
        self.connections.close_all()

    def stop(self) -> None:
        self.stop_network()