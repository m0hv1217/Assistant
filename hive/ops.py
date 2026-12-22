# -*- coding: utf-8 -*-
"""HiveLink v1 只读 ops 客户端（Assistant 侧）：能力详情 + 事件清单/缩略图/原文件分块。

本模块只作为客户端调用对端（手机 MU 2.8/10）的 POST /hive/v0/ops；
支持三个只读 op：events.list / events.thumb / events.file。
Assistant 自己不实现 /hive/v0/ops 服务端（其主端口仍返回 404）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from . import caps as caps_mod
from . import client as client_mod
from .identity import display_fingerprint
from .wire import HiveError

OPS_PATH = "/hive/v0/ops"
OPS_CODES = ("bad_request", "forbidden", "not_found", "rate_limited", "internal", "unreachable")
FILE_MAX_BYTES = 209715200
FILE_CHUNK_MAX = 4194304
FILE_CHUNK_DEFAULT = 4194304
FILE_CONTENT_TYPES = ("video/mp4", "audio/mp4")
_DECIMAL_RE = re.compile(r"^[0-9]+$")

DEFAULT_MESSAGES: Dict[str, str] = {
    "bad_request": "请求参数不对",
    "forbidden": "对方还没给你开权限",
    "not_found": "对方说没有这条数据",
    "rate_limited": "请求太频繁，稍后再试",
    "internal": "对方处理出错",
    "unreachable": "对方不在线或没响应",
}


class OpsError(Exception):
    """ops 客户端错误：code 限定为 OPS_CODES 六种字面量。"""

    def __init__(self, code: str, message: str, status: int = 0):
        self.code: str = code if code in OPS_CODES else "internal"
        self.message: str = str(message)
        self.status: int = int(status)
        super().__init__(self.message)


def status_to_code(status: int) -> str:
    """把 HTTP 状态映射为 ops 错误码（没有信封时的兜底）。"""
    try:
        s = int(status)
    except Exception:
        return "internal"
    if s == 400:
        return "bad_request"
    if s in (401, 403):
        return "forbidden"
    if s == 404:
        return "not_found"
    if s == 429:
        return "rate_limited"
    if 500 <= s <= 599:
        return "internal"
    return "internal"


def _decode_error_obj(err: Any, status: int) -> OpsError:
    fallback = status_to_code(status)
    if isinstance(err, dict):
        raw_code = err.get("code")
        code = raw_code if isinstance(raw_code, str) and raw_code in OPS_CODES else fallback
        msg = err.get("message")
        if not isinstance(msg, str) or not msg.strip():
            msg = DEFAULT_MESSAGES.get(code, "对方处理出错")
        return OpsError(code, msg, status)
    return OpsError(fallback, DEFAULT_MESSAGES.get(fallback, "对方处理出错"), status)


def parse_ops_json(status: int, body_bytes: Any) -> Any:
    """解析 /hive/v0/ops 的 JSON 回复，成功返回 result，否则抛 OpsError。

    - 200：轻信封 body（{ok:true, op, result}）或裸 body；错误信封 {error:{...}} 也会映射。
    - 非 200：错误信封优先用 envelope 的 code/message；无信封则按 HTTP 状态映射成中文 message。
    - 非 JSON / 坏 JSON：OpsError("internal", "对方回复看不懂")。
    """
    if isinstance(body_bytes, str):
        raw = body_bytes.encode("utf-8")
    elif isinstance(body_bytes, (bytes, bytearray)):
        raw = bytes(body_bytes)
    else:
        raw = b""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        raise OpsError("internal", "对方回复看不懂", status)

    if isinstance(obj, dict):
        if isinstance(obj.get("error"), dict):
            raise _decode_error_obj(obj["error"], status)
        inner_err = obj.get("body")
        if isinstance(inner_err, dict) and isinstance(inner_err.get("error"), dict):
            raise _decode_error_obj(inner_err["error"], status)

    if status == 200:
        if not isinstance(obj, dict):
            raise OpsError("internal", "对方回复看不懂", status)
        body: Any = obj
        if isinstance(obj.get("body"), dict) and (
            "proto" in obj or "message_id" in obj or "created_at" in obj
        ):
            body = obj["body"]
        if not isinstance(body, dict):
            raise OpsError("internal", "对方回复看不懂", status)
        if isinstance(body.get("error"), dict):
            raise _decode_error_obj(body["error"], status)
        if body.get("ok") is not True:
            raise OpsError("internal", "对方回复看不懂", status)
        if "result" not in body:
            raise OpsError("internal", "对方回复看不懂", status)
        return body["result"]

    code = status_to_code(status)
    raise OpsError(code, DEFAULT_MESSAGES.get(code, "对方处理出错"), status)


def verify_caps_against_declaration(caps_obj: Any, declared: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """核对取回能力表与已接受声明（纯函数）。

    返回 {"caps_digest":..., "verified": True/False/None,
          "checks": {"self_digest_ok": bool, "matches_declaration": bool|None, "reasons": [...]}}
    没有已接受声明时 verified=None（不算不一致），仍给出 self_digest_ok。
    """
    reasons: List[str] = []
    self_digest_ok = False
    recomputed: Optional[str] = None
    reported: Any = None

    if isinstance(caps_obj, dict):
        reported = caps_obj.get("caps_digest")
        try:
            recomputed = caps_mod.compute_caps_digest(caps_obj)
        except Exception:
            recomputed = None
        self_digest_ok = bool(
            isinstance(recomputed, str) and isinstance(reported, str) and reported == recomputed
        )
    else:
        reasons.append("能力表不是 JSON 对象")

    digest_out: Optional[str] = None
    if isinstance(recomputed, str):
        digest_out = recomputed
    elif isinstance(reported, str):
        digest_out = reported

    if not isinstance(declared, dict):
        if isinstance(caps_obj, dict) and not self_digest_ok:
            reasons.append("摘要自洽校验不通过")
        return {
            "caps_digest": digest_out,
            "verified": None,
            "checks": {
                "self_digest_ok": self_digest_ok,
                "matches_declaration": None,
                "reasons": reasons,
            },
        }

    d_rev = declared.get("revision")
    d_digest = declared.get("digest")
    d_schema = declared.get("schema_version")
    matches = True
    if isinstance(caps_obj, dict):
        if not self_digest_ok:
            reasons.append("取回能力表的 caps_digest 与重算值不一致")
        if not (isinstance(reported, str) and reported == d_digest):
            reasons.append("caps_digest 与已接受声明不一致")
            matches = False
        rev = caps_obj.get("caps_revision")
        schema = caps_obj.get("caps_schema_version")
        if isinstance(rev, bool) or not isinstance(rev, int) or rev != d_rev:
            reasons.append("caps_revision 与已接受声明不一致")
            matches = False
        if isinstance(schema, bool) or not isinstance(schema, int) or schema != d_schema:
            reasons.append("caps_schema_version 与已接受声明不一致")
            matches = False
    else:
        matches = False

    verified = bool(self_digest_ok and matches)
    return {
        "caps_digest": digest_out,
        "verified": verified,
        "checks": {
            "self_digest_ok": self_digest_ok,
            "matches_declaration": matches,
            "reasons": reasons,
        },
    }


def _open_client(server: Any, peer_node_id: str, timeout: float = 5.0) -> Any:
    """解析对端端点并构造（未连接的）mTLS HiveClient。"""
    rec = server.trust_store.get(peer_node_id)
    if not rec or rec.get("trust_status") != "trusted":
        raise OpsError("forbidden", "不是已信任设备", 403)
    try:
        host, port = server._resolve_peer_endpoint(peer_node_id)
    except Exception:
        host, port = None, None
    if not host or not port:
        raise OpsError("unreachable", "对方不在线或没响应", 0)
    return client_mod.HiveClient(
        server.identity,
        rec,
        str(host),
        int(port),
        timeout=float(timeout),
        registry=getattr(server, "connections", None),
    )


def _write_audit(server: Any, peer_node_id: str, op: str, ok: bool,
                 error: str = "", count: int = 0) -> None:
    audit = getattr(server, "audit", None)
    if audit is None:
        return
    try:
        audit.write(
            "ops_call",
            peer_node_id=peer_node_id,
            op=op,
            ok=bool(ok),
            error=error or "",
            count=int(count or 0),
        )
    except Exception:
        pass


def _result_count(result: Any) -> int:
    if isinstance(result, dict):
        count = result.get("count")
        if isinstance(count, int) and not isinstance(count, bool):
            return int(count)
        items = result.get("items")
        if isinstance(items, list):
            return len(items)
    return 0


def ops_call(server: Any, peer_node_id: str, op: str,
             args: Optional[Dict[str, Any]] = None, timeout: float = 5.0) -> Any:
    """mTLS POST /hive/v0/ops（裸 JSON），返回 result；全程写 PC 审计 ops_call。"""
    if args is None:
        args = {}
    payload = {"op": op, "args": args}
    try:
        cli = _open_client(server, peer_node_id, timeout)
        with cli:
            status, _content_type, raw = cli.request_raw(
                "POST", OPS_PATH, body=payload, timeout=timeout
            )
        result = parse_ops_json(status, raw)
        _write_audit(server, peer_node_id, op, True, "", _result_count(result))
        return result
    except OpsError as exc:
        _write_audit(server, peer_node_id, op, False, exc.code, 0)
        raise
    except Exception as exc:
        _write_audit(server, peer_node_id, op, False, "unreachable", 0)
        raise OpsError("unreachable", "对方不在线或没响应", 0) from exc


def ops_thumb(server: Any, peer_node_id: str, event_id: str, timeout: float = 5.0) -> bytes:
    """取缩略图：200 + Content-Type image/jpeg 返回原始字节；否则映射 OpsError。"""
    payload = {"op": "events.thumb", "args": {"id": event_id}}
    try:
        cli = _open_client(server, peer_node_id, timeout)
        with cli:
            status, content_type, raw = cli.request_raw(
                "POST", OPS_PATH, body=payload, timeout=timeout,
                headers={"Accept": "image/jpeg"},
            )
        ctype = (content_type or "").split(";", 1)[0].strip().lower()
        if status == 200 and ctype.startswith("image/jpeg"):
            _write_audit(server, peer_node_id, "events.thumb", True, "", 0)
            return bytes(raw)
        parse_ops_json(status, raw)  # 正常情况下抛出 OpsError
        raise OpsError("internal", "对方回复看不懂", status)
    except OpsError as exc:
        _write_audit(server, peer_node_id, "events.thumb", False, exc.code, 0)
        raise
    except Exception as exc:
        _write_audit(server, peer_node_id, "events.thumb", False, "unreachable", 0)
        raise OpsError("unreachable", "对方不在线或没响应", 0) from exc


def _header_int(headers: Dict[str, str], name: str, lo: int, hi: int) -> Optional[int]:
    """严格解析十进制响应头；缺失/非纯十进制/越界返回 None。"""
    raw = headers.get(name)
    if raw is None:
        return None
    s = str(raw).strip()
    if not _DECIMAL_RE.fullmatch(s):
        return None
    try:
        n = int(s)
    except Exception:
        return None
    if n < lo or n > hi:
        return None
    return n


def ops_file_chunk(server: Any, peer_node_id: str, event_id: str,
                   offset: int, length: int, timeout: float = 20.0) -> Dict[str, Any]:
    """取 events.file 的一个分块（本函数不写审计，由调用方整单记一条）。

    请求 POST /hive/v0/ops {"op":"events.file","args":{"id","offset","length"}}。
    成功 200 二进制无信封：Content-Type ∈ {video/mp4, audio/mp4}，响应头
    X-File-Size / X-Offset / X-Length 必须与正文及请求一致；否则抛 OpsError。
    """
    payload = {
        "op": "events.file",
        "args": {"id": event_id, "offset": int(offset), "length": int(length)},
    }
    try:
        cli = _open_client(server, peer_node_id, timeout)
        with cli:
            status, headers, raw = cli.request_raw_headers(
                "POST", OPS_PATH, body=payload, timeout=timeout
            )
    except OpsError:
        raise
    except HiveError as exc:
        if exc.code in ("forbidden", "unauthorized"):
            raise OpsError("forbidden", exc.message or DEFAULT_MESSAGES["forbidden"], 403) from exc
        if exc.code in ("unavailable", "unreachable"):
            raise OpsError("unreachable", DEFAULT_MESSAGES["unreachable"], 0) from exc
        code = exc.code if exc.code in OPS_CODES else "internal"
        raise OpsError(code, exc.message or DEFAULT_MESSAGES.get(code, "对方处理出错"),
                       exc.status if exc.status else 0) from exc
    except Exception as exc:
        raise OpsError("unreachable", DEFAULT_MESSAGES["unreachable"], 0) from exc

    if status != 200:
        parse_ops_json(status, raw)  # 正常情况下抛出 OpsError
        code = status_to_code(status)
        raise OpsError(code, DEFAULT_MESSAGES.get(code, "对方处理出错"), status)

    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    ctype = str(hdrs.get("content-type") or "").split(";", 1)[0].strip().lower()
    data = bytes(raw) if isinstance(raw, (bytes, bytearray)) else b""
    file_size = _header_int(hdrs, "x-file-size", 1, FILE_MAX_BYTES)
    x_offset = _header_int(hdrs, "x-offset", 0, FILE_MAX_BYTES)
    x_length = _header_int(hdrs, "x-length", 1, FILE_CHUNK_MAX)
    if (ctype not in FILE_CONTENT_TYPES or file_size is None or x_offset is None
            or x_length is None or x_offset != int(offset) or x_length != len(data)):
        raise OpsError("internal", "对方回复缺响应头/看不懂", status)
    return {
        "data": data,
        "size": file_size,
        "offset": x_offset,
        "length": x_length,
        "content_type": ctype,
    }


def _caps_node_view(server: Any, peer_node_id: str, rec: Optional[Dict[str, Any]],
                    declared: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    row: Optional[Dict[str, Any]] = None
    try:
        for r in server.get_nodes_view():
            if isinstance(r, dict) and r.get("node_id") == peer_node_id:
                row = r
                break
    except Exception:
        row = None
    if rec is None:
        try:
            rec = server.trust_store.get(peer_node_id)
        except Exception:
            rec = None
    rec = rec or {}
    row = row or {}
    stmt = row.get("statement") if isinstance(row.get("statement"), dict) else {}
    name = row.get("name") or rec.get("peer_name") or stmt.get("name") or peer_node_id[:8]
    fp = rec.get("key_fingerprint") or stmt.get("key_fingerprint") or ""
    if not isinstance(fp, str):
        fp = ""
    self_status = stmt.get("node_status") or row.get("node_status") or "unknown"
    caps_rev = row.get("caps_revision")
    if caps_rev is None and isinstance(declared, dict):
        caps_rev = declared.get("revision")
    caps_schema = row.get("caps_schema_version")
    if caps_schema is None and isinstance(declared, dict):
        caps_schema = declared.get("schema_version")
    source = row.get("source")
    if not isinstance(source, dict):
        source = {"kind": "direct", "hops": 0}
    addrs = row.get("addrs")
    if not isinstance(addrs, list):
        addrs = []
    return {
        "node_id": peer_node_id,
        "name": str(name) if name else peer_node_id[:8],
        "key_fingerprint": fp,
        "key_fingerprint_display": display_fingerprint(fp) if fp else "",
        "node_status": str(self_status),
        "link_status": str(row.get("link_status") or "unknown"),
        "session_status": str(row.get("session_status") or "none"),
        "caps_revision": caps_rev,
        "caps_schema_version": caps_schema,
        "source": source,
        "addrs": addrs,
    }


def peer_caps_detail(server: Any, peer_node_id: str, timeout: float = 5.0) -> Dict[str, Any]:
    """mTLS 先 whoami 核对 node_id，再 GET /hive/v0/caps 并核对已接受签名声明。"""
    rec = server.trust_store.get(peer_node_id)
    if not rec or rec.get("trust_status") != "trusted":
        raise OpsError("forbidden", "不是已信任设备", 403)
    try:
        cli = _open_client(server, peer_node_id, timeout)
        with cli:
            who = cli.whoami()
            if not isinstance(who, dict) or who.get("node_id") != peer_node_id:
                raise OpsError("forbidden", "对端身份不一致", 403)
            caps_obj = cli.caps()
    except OpsError:
        raise
    except HiveError as exc:
        if exc.code in ("forbidden", "unauthorized"):
            raise OpsError("forbidden", "对端身份不一致", 403) from exc
        raise OpsError("unreachable", "对方不在线或没响应", 0) from exc
    except Exception as exc:
        raise OpsError("unreachable", "对方不在线或没响应", 0) from exc

    declared: Optional[Dict[str, Any]] = None
    try:
        declared = server.table.caps_declared(peer_node_id)
    except Exception:
        declared = None
    verification = verify_caps_against_declaration(caps_obj, declared)
    node = _caps_node_view(server, peer_node_id, rec, declared)
    return {
        "ok": True,
        "caps": caps_obj,
        "caps_digest": verification["caps_digest"],
        "verified": verification["verified"],
        "checks": verification["checks"],
        "node": node,
    }