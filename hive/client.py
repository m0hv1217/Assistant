# -*- coding: utf-8 -*-
"""正常端口 mTLS 客户端与配对端口 TLS 1.3 单向客户端。"""
from __future__ import annotations

import socket
import ssl
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from typing import Any, Dict, Optional, Tuple

from . import PROTO
from .identity import Identity, b64e, fingerprint_from_cert_der, spki_der_from_public_key
from .wire import HiveError, RawHttpConnection, envelope, json_bytes, open_raw_http


def _tls13_only(ctx: ssl.SSLContext) -> ssl.SSLContext:
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def make_pair_client_context() -> ssl.SSLContext:
    """配对阶段：TLS 1.3 单向，不校验 CA；对端证书由上层用 SPKI 指纹固定校验。"""
    ctx = _tls13_only(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def make_mtls_client_context(identity: Identity, peer_cert_pem: str,
                             verify_chain: bool = True) -> ssl.SSLContext:
    """正常通信：TLS 1.3 双向 + 仅加载该对端证书作为 trust anchor。

    首选手工链校验；若对端用同一身份密钥重签了证书（SPKI 指纹不变），
    调用方可退回 verify_chain=False，但握手后仍必须完成 SPKI 固定校验。
    """
    if not isinstance(peer_cert_pem, str) or "BEGIN CERTIFICATE" not in peer_cert_pem:
        raise HiveError("forbidden", "对端信任记录缺少证书，无法建立 mTLS")
    ctx = _tls13_only(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED if verify_chain else ssl.CERT_NONE
    ctx.load_cert_chain(certfile=str(identity.cert_path), keyfile=str(identity.key_path))
    if verify_chain:
        ctx.load_verify_locations(cadata=peer_cert_pem)
    return ctx


def _peer_cert_der(sock: Any) -> bytes:
    try:
        der = sock.getpeercert(binary_form=True)
    except Exception as exc:
        raise HiveError("unauthorized", "无法读取对端 TLS 证书") from exc
    if not der:
        raise HiveError("unauthorized", "对端未提交 TLS 证书")
    return der


def _raise_for_wire_error(status: int, obj: Any) -> None:
    if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
        err = obj["error"]
        raise HiveError(str(err.get("code") or "bad_request"),
                        str(err.get("message") or "对端返回错误"),
                        bool(err.get("retryable", False)), status=status)
    if status >= 400:
        raise HiveError("bad_request", f"对端返回 HTTP {status}", status=status)


def _unwrap_wire(status: int, obj: Any) -> Any:
    _raise_for_wire_error(status, obj)
    if isinstance(obj, dict) and "body" in obj and ("proto" in obj or "message_id" in obj):
        return obj["body"]
    return obj


class HiveClient:
    """可保持 HTTP/1.1 keep-alive 的 mTLS 客户端。"""

    def __init__(self, identity: Identity, trust_record: Dict[str, Any], host: str, port: int,
                 timeout: float = 5.0, registry: Optional[Any] = None):
        if not trust_record or trust_record.get("trust_status") != "trusted":
            raise HiveError("forbidden", "对端不在信任列表")
        self.identity = identity
        self.trust = dict(trust_record)
        self.peer_id = self.trust.get("peer_node_id") or self.trust.get("node_id")
        self.host = str(host)
        self.port = int(port)
        self.timeout = float(timeout)
        self.registry = registry
        self.conn: Optional[RawHttpConnection] = None
        self._peer_cert_pem = self.trust.get("peer_certificate_pem", "")
        self._ctx = make_mtls_client_context(identity, self._peer_cert_pem, verify_chain=True)
        self._pinned_ctx = make_mtls_client_context(identity, self._peer_cert_pem, verify_chain=False)
        self._expected_fp = self.trust.get("key_fingerprint")
        self._expected_pub = self.trust.get("peer_identity_public_key")

    def connect(self) -> None:
        if self.conn is not None and not self.conn.closed:
            return
        self.close()
        try:
            conn = open_raw_http(self.host, self.port, ssl_context=self._ctx, timeout=self.timeout)
        except ssl.SSLCertVerificationError:
            # 同一 SPKI 重签证书时，链校验可能因旧证书字节而失败；改为握手后严格 SPKI 固定校验。
            conn = open_raw_http(self.host, self.port, ssl_context=self._pinned_ctx, timeout=self.timeout)
        try:
            der = _peer_cert_der(conn.sock)
            fp = fingerprint_from_cert_der(der)
            if fp != self._expected_fp:
                raise HiveError("forbidden", "对端证书 SPKI 指纹与信任记录不符")
            if self._expected_pub:
                cert = x509.load_der_x509_certificate(der)
                pub = cert.public_key()
                if b64e(spki_der_from_public_key(pub)) != self._expected_pub:
                    raise HiveError("forbidden", "对端证书公钥与信任记录不符")
            self.conn = conn
            if self.registry is not None:
                self.registry.register(self.peer_id, conn.sock, direction="outbound", owner=self)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

    def _drop_connection(self) -> None:
        conn = self.conn
        self.conn = None
        if conn is not None:
            if self.registry is not None:
                self.registry.unregister_socket(conn.sock)
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        self._drop_connection()

    def __enter__(self) -> "HiveClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def request(self, method: str, path: str, body: Any = None, wrap_envelope: bool = True) -> Tuple[int, Any]:
        if self.conn is None or self.conn.closed:
            self.connect()
        assert self.conn is not None
        try:
            status, _headers, obj = self.conn.request_json(
                method, path, body=body, wrap_envelope=wrap_envelope, close=False
            )
            payload = _unwrap_wire(status, obj)
            if self.conn.closed:
                self.close()
            return status, payload
        except HiveError as exc:
            if exc.status in (401, 403):
                self.close()
            raise
        except (ssl.SSLError, ConnectionError, OSError, socket.timeout) as exc:
            self.close()
            raise HiveError("unavailable", f"连接对端失败：{type(exc).__name__}", retryable=True) from exc

    def _request_raw_common(self, method: str, path: str, body: Any = None,
                            timeout: Optional[float] = None,
                            headers: Optional[Dict[str, str]] = None,
                            wrap_envelope: bool = False) -> Tuple[int, Dict[str, str], bytes]:
        """mTLS 原始请求公共实现：返回 (status, headers_lower, raw_bytes)。"""
        if self.conn is None or self.conn.closed:
            self.connect()
        assert self.conn is not None
        old_timeout: Optional[float] = None
        if timeout is not None:
            try:
                old_timeout = self.conn.sock.gettimeout()
                self.conn.sock.settimeout(float(timeout))
            except Exception:
                old_timeout = None
        if body is None:
            encoded = None
        elif isinstance(body, (bytes, bytearray)):
            encoded = bytes(body)
        else:
            payload = envelope(body) if wrap_envelope else body
            encoded = json_bytes(payload)
        try:
            status, hdrs, raw = self.conn.request_bytes(
                method, path, encoded, headers=headers, close=False
            )
            lower = {str(k).lower(): str(v) for k, v in (hdrs or {}).items()}
            if self.conn.closed:
                self.close()
            return status, lower, raw
        except HiveError as exc:
            if exc.status in (401, 403):
                self.close()
            raise
        except (ssl.SSLError, ConnectionError, OSError, socket.timeout) as exc:
            self.close()
            raise HiveError("unavailable", f"连接对端失败：{type(exc).__name__}", retryable=True) from exc
        finally:
            if (timeout is not None and old_timeout is not None
                    and self.conn is not None and not self.conn.closed):
                try:
                    self.conn.sock.settimeout(old_timeout)
                except Exception:
                    pass

    def request_raw(self, method: str, path: str, body: Any = None,
                    timeout: Optional[float] = None,
                    headers: Optional[Dict[str, str]] = None,
                    wrap_envelope: bool = False) -> Tuple[int, str, bytes]:
        """mTLS 原始请求：返回 (status, content_type, raw_bytes)，不做 JSON 解码。"""
        status, hdrs, raw = self._request_raw_common(
            method, path, body=body, timeout=timeout, headers=headers,
            wrap_envelope=wrap_envelope,
        )
        return status, str(hdrs.get("content-type") or ""), raw

    def request_raw_headers(self, method: str, path: str, body: Any = None,
                            timeout: Optional[float] = None,
                            headers: Optional[Dict[str, str]] = None,
                            wrap_envelope: bool = False) -> Tuple[int, Dict[str, str], bytes]:
        """mTLS 原始请求：返回 (status, headers_lower, raw_bytes)，不做 JSON 解码。"""
        return self._request_raw_common(
            method, path, body=body, timeout=timeout, headers=headers,
            wrap_envelope=wrap_envelope,
        )

    def get(self, path: str) -> Any:
        _status, payload = self.request("GET", path)
        return payload

    def post(self, path: str, body: Dict[str, Any]) -> Any:
        _status, payload = self.request("POST", path, body=body, wrap_envelope=True)
        return payload

    def whoami(self) -> Any:
        body = self.get("/hive/v0/whoami")
        if isinstance(body, dict) and self.peer_id and body.get("node_id") != self.peer_id:
            self.close()
            raise HiveError("forbidden", "identity_mismatch")
        return body

    def ping(self) -> Any:
        return self.get("/hive/v0/ping")

    def caps(self) -> Any:
        return self.get("/hive/v0/caps")

    def table(self) -> Any:
        return self.get("/hive/v0/table")

    def table_sync(self, since: Dict[str, int], statements: list) -> Any:
        payload = self.post("/hive/v0/table/sync", {"since": since, "statements": statements})
        if not isinstance(payload, dict):
            raise HiveError("bad_request", "table/sync 响应格式错误")
        return payload

    def bye(self, reason: str = "shutdown") -> Any:
        return self.post("/hive/v0/bye", {"reason": reason})

    def revoke(self, target_node_id: str) -> Any:
        return self.post("/hive/v0/revoke", {"target_node_id": target_node_id})


def _pair_request(host: str, port: int, path: str, payload: Dict[str, Any],
                  expected_fingerprint: Optional[str] = None, timeout: float = 10.0) -> Dict[str, Any]:
    ctx = make_pair_client_context()
    conn = open_raw_http(host, int(port), ssl_context=ctx, timeout=timeout)
    try:
        der = _peer_cert_der(conn.sock)
        fp = fingerprint_from_cert_der(der)
        if expected_fingerprint is not None and fp != expected_fingerprint:
            raise HiveError("forbidden", "配对端口对端证书指纹与预期不符")
        status, _headers, obj = conn.request_json(
            "POST", path, body=payload, wrap_envelope=True, close=True
        )
        body = _unwrap_wire(status, obj)
        if not isinstance(body, dict):
            raise HiveError("bad_request", "配对端口响应格式错误")
        cert_pem = x509.load_der_x509_certificate(der).public_bytes(
            serialization.Encoding.PEM
        ).decode("ascii")
        try:
            peer_ip = conn.sock.getpeername()[0]
        except Exception:
            peer_ip = host
        return {
            "body": body,
            "tls_cert_der": der,
            "tls_cert_pem": cert_pem,
            "tls_fingerprint": fp,
            "peer_ip": peer_ip,
            "status": status,
        }
    except (ssl.SSLError, ConnectionError, OSError, socket.timeout) as exc:
        raise HiveError("unavailable", f"连接配对端口失败：{type(exc).__name__}", retryable=True) from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass


def pair_begin(host: str, port: int, payload: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    return _pair_request(host, port, "/hive/v0/pair/begin", payload, timeout=timeout)


def pair_accept(host: str, port: int, payload: Dict[str, Any], expected_fingerprint: Optional[str],
                timeout: float = 10.0) -> Dict[str, Any]:
    return _pair_request(host, port, "/hive/v0/pair/accept", payload,
                         expected_fingerprint=expected_fingerprint, timeout=timeout)


def pair_cancel(host: str, port: int, payload: Dict[str, Any], expected_fingerprint: Optional[str] = None,
                timeout: float = 5.0) -> Dict[str, Any]:
    return _pair_request(host, port, "/hive/v0/pair/cancel", payload,
                         expected_fingerprint=expected_fingerprint, timeout=timeout)