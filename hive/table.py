# -*- coding: utf-8 -*-
"""签名声明、验签、counter 合并规则与节点表。

签名载荷固定为 11 个字段（v0.3 §9.1 勘误）：
domain = b"hivelink-node-statement-v0\\n" + JCS(11 fields)
outer   = identity_public_key / signature_alg / signature (+ key_fingerprint 非签名)
"""
from __future__ import annotations

import copy
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import (
    LINK_STATUSES,
    NODE_STATUSES,
    PROTO,
    SIGNATURE_ALG,
    SIGNED_STATEMENT_FIELDS,
    STATEMENT_TTL_MS,
)
from . import caps as caps_mod
from . import jcs
from .identity import (
    Identity,
    b64d,
    display_fingerprint,
    is_hex32,
    parse_public_key_b64,
    sign_statement_fields,
    validate_uuid4,
    verify_key_fingerprint_consistency,
    verify_statement_fields_b64,
)
from .store import NodeStore, TrustStore
from .wire import now_ms

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MAX_TTL_MS = 300_000
BYE_UP_GUARD_MS = 5_000


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def signed_fields_from(statement: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(statement, dict):
        raise ValueError("statement 必须是对象")
    missing = [k for k in SIGNED_STATEMENT_FIELDS if k not in statement]
    if missing:
        raise ValueError("statement 缺少签名字段: " + ",".join(missing))
    return {k: statement[k] for k in SIGNED_STATEMENT_FIELDS}


def _validate_signed_fields(fields: Dict[str, Any]) -> Optional[str]:
    origin = fields.get("origin_node_id")
    if not validate_uuid4(origin):
        return "bad_origin_node_id"
    boot_id = fields.get("boot_id")
    if not isinstance(boot_id, str) or not is_hex32(boot_id):
        return "bad_boot_id"
    counter = fields.get("counter")
    if not _is_int(counter) or counter < 0:
        return "bad_counter"
    name = fields.get("name")
    if not isinstance(name, str) or not name or len(name) > 64:
        return "bad_name"
    if fields.get("node_status") not in NODE_STATUSES:
        return "bad_node_status"
    if not _is_int(fields.get("key_version")) or fields["key_version"] < 1:
        return "bad_key_version"
    if not _is_int(fields.get("caps_schema_version")) or fields["caps_schema_version"] < 1:
        return "bad_caps_schema_version"
    if not _is_int(fields.get("caps_revision")) or fields["caps_revision"] < 1:
        return "bad_caps_revision"
    digest = fields.get("caps_digest")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        return "bad_caps_digest"
    issued = fields.get("issued_at")
    expires = fields.get("expires_at")
    if not _is_int(issued) or not _is_int(expires) or issued <= 0 or expires <= issued:
        return "bad_timestamps"
    return None


def sign_statement(identity: Identity, caps: Dict[str, Any], boot_id: str,
                   node_status: str, counter: int, name: Optional[str] = None,
                   issued_at: Optional[int] = None, expires_at: Optional[int] = None) -> Dict[str, Any]:
    now = now_ms()
    issued = now if issued_at is None else int(issued_at)
    expires = (issued + STATEMENT_TTL_MS) if expires_at is None else int(expires_at)
    fields: Dict[str, Any] = {
        "origin_node_id": identity.node_id,
        "boot_id": boot_id,
        "counter": int(counter),
        "name": (name or identity.name)[:64],
        "node_status": node_status,
        "key_version": identity.key_version,
        "caps_schema_version": caps["caps_schema_version"],
        "caps_revision": caps["caps_revision"],
        "caps_digest": caps["caps_digest"],
        "issued_at": issued,
        "expires_at": expires,
    }
    signature = sign_statement_fields(identity.private_key, fields)
    statement = dict(fields)
    statement["identity_public_key"] = identity.identity_public_key
    statement["key_fingerprint"] = identity.key_fingerprint
    statement["signature_alg"] = SIGNATURE_ALG
    statement["signature"] = signature
    return statement


def validate_statement(statement: Dict[str, Any], trust_record: Optional[Dict[str, Any]] = None,
                       now: Optional[int] = None, verify_expired: bool = True) -> Dict[str, Any]:
    """校验声明结构与签名；返回 {ok, reason, ...}，不修改任何状态。"""
    now_val = now_ms() if now is None else int(now)
    out: Dict[str, Any] = {
        "ok": False,
        "reason": "",
        "signature_valid": False,
        "identity_verified": False,
        "trust_status": "unknown",
    }
    if not isinstance(statement, dict):
        out["reason"] = "not_object"
        return out
    if statement.get("signature_alg") != SIGNATURE_ALG:
        out["reason"] = "unsupported_signature_alg"
        return out
    try:
        fields = signed_fields_from(statement)
    except ValueError as exc:
        out["reason"] = "missing_fields"
        out["message"] = str(exc)
        return out
    reason = _validate_signed_fields(fields)
    if reason:
        out["reason"] = reason
        return out
    pub_b64 = statement.get("identity_public_key")
    signature = statement.get("signature")
    if not isinstance(pub_b64, str) or not isinstance(signature, str):
        out["reason"] = "missing_outer_fields"
        return out
    try:
        pub_embedded, _spki, fp_embedded = parse_public_key_b64(pub_b64)
    except Exception:
        out["reason"] = "bad_identity_public_key"
        return out
    stmt_fp = statement.get("key_fingerprint")
    if stmt_fp is not None and (not isinstance(stmt_fp, str) or stmt_fp != fp_embedded):
        out["reason"] = "fingerprint_mismatch"
        return out
    out["fingerprint"] = fp_embedded
    out["fields"] = fields
    out["statement_public_key"] = pub_embedded

    trust_status = "unknown"
    verify_pub = pub_embedded
    identity_verified = False
    if trust_record is not None:
        trust_status = str(trust_record.get("trust_status") or "unknown")
        rec_pub_b64 = trust_record.get("peer_identity_public_key")
        rec_fp = trust_record.get("key_fingerprint")
        try:
            if rec_pub_b64:
                rec_pub, _rder, rec_calc_fp = parse_public_key_b64(rec_pub_b64)
            else:
                rec_pub = None
                rec_calc_fp = rec_fp
        except Exception:
            out["reason"] = "bad_trust_record"
            out["trust_status"] = trust_status
            return out
        if rec_fp and rec_calc_fp != rec_fp:
            out["reason"] = "bad_trust_record"
            out["trust_status"] = trust_status
            return out
        # 已信任/已撤销节点必须使用本地信任记录里的公钥（§9.1 / S11）。
        if rec_pub is not None:
            if rec_calc_fp != fp_embedded:
                out["reason"] = "identity_mismatch"
                out["trust_status"] = trust_status
                out["signature_valid"] = False
                return out
            verify_pub = rec_pub
        elif rec_calc_fp and rec_calc_fp != fp_embedded:
            out["reason"] = "identity_mismatch"
            out["trust_status"] = trust_status
            out["signature_valid"] = False
            return out
        if trust_status == "trusted":
            identity_verified = True
    out["trust_status"] = trust_status
    out["identity_verified"] = identity_verified

    if not verify_statement_fields_b64(verify_pub, fields, signature):
        out["reason"] = "invalid_signature"
        out["signature_valid"] = False
        return out
    if verify_expired and fields["expires_at"] <= now_val:
        out["reason"] = "expired"
        return out
    ttl = min(fields["expires_at"] - fields["issued_at"], MAX_TTL_MS)
    if ttl <= 0:
        out["reason"] = "expired"
        return out
    out["ok"] = True
    out["signature_valid"] = True
    out["ttl_ms"] = ttl
    return out


def _signed_canon(statement: Dict[str, Any]) -> bytes:
    return jcs.dumps(signed_fields_from(statement))


def _caps_summary_from_fields(fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rev = fields.get("caps_revision")
    digest = fields.get("caps_digest")
    schema = fields.get("caps_schema_version")
    if (not _is_int(rev) or rev < 1 or not isinstance(digest, str)
            or not DIGEST_RE.fullmatch(digest) or not _is_int(schema) or schema < 1):
        return None
    return {"revision": int(rev), "digest": str(digest), "schema_version": int(schema)}


def _caps_summary_from_row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    rev = row.get("caps_revision")
    digest = row.get("caps_digest")
    schema = row.get("caps_schema_version")
    if (not _is_int(rev) or rev < 1 or not isinstance(digest, str)
            or not DIGEST_RE.fullmatch(digest) or not _is_int(schema) or schema < 1):
        stmt = row.get("statement")
        if not isinstance(stmt, dict):
            return None
        try:
            fields = signed_fields_from(stmt)
        except ValueError:
            return None
        return _caps_summary_from_fields(fields)
    return {"revision": int(rev), "digest": str(digest), "schema_version": int(schema)}


class NodeTable:
    """节点表合并与本地 TTL / 链路状态维护。"""

    def __init__(self, self_node_id: str, node_store: NodeStore, trust_store: TrustStore,
                 audit: Optional[Any] = None, log: Optional[Callable[[str], None]] = None,
                 now_fn: Callable[[], int] = now_ms):
        self.self_node_id = self_node_id
        self.store = node_store
        self.trust_store = trust_store
        self.audit = audit
        self.log = log or (lambda _m: None)
        self.now_fn = now_fn
        self._caps_declared: Dict[str, Dict[str, Any]] = {}
        self._peer_caps: Dict[str, Dict[str, Any]] = {}
        self._caps_pending: Dict[str, Dict[str, Any]] = {}
        self._bye_guard_until: Dict[str, int] = {}
        self._lock = __import__("threading").RLock()
        self._load_caps_state()

    def _load_caps_state(self) -> None:
        for row in self.store.all_rows():
            nid = row.get("node_id")
            if not isinstance(nid, str) or not nid:
                continue
            decl = _caps_summary_from_row(row)
            if decl:
                self._caps_declared[nid] = dict(decl)
            vrev = row.get("caps_verified_revision")
            vdigest = row.get("caps_verified_digest")
            vschema = row.get("caps_verified_schema_version")
            if (_is_int(vrev) and vrev >= 1 and isinstance(vdigest, str)
                    and DIGEST_RE.fullmatch(vdigest) and _is_int(vschema) and vschema >= 1):
                self._peer_caps[nid] = {
                    "revision": int(vrev),
                    "digest": str(vdigest),
                    "schema_version": int(vschema),
                }
            if decl and not row.get("caps_conflict"):
                verified = self._peer_caps.get(nid)
                if not verified or verified != decl:
                    self._caps_pending[nid] = dict(decl)

    def pending_caps(self, origin: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._caps_pending.get(origin)
            return dict(cur) if cur else None

    def peer_caps(self, origin: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._peer_caps.get(origin)
            return dict(cur) if cur else None

    def caps_declared(self, origin: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._caps_declared.get(origin)
            return dict(cur) if cur else None

    def apply_caps(self, origin: str, caps_obj: Any,
                   expected: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
        """四项校验通过才更新对端 caps 视图；任一项失败标 caps_conflict 且不覆盖旧值。"""
        with self._lock:
            declared = self._caps_declared.get(origin)
            if declared is None:
                declared = _caps_summary_from_row(self.store.get(origin))
                if declared:
                    self._caps_declared[origin] = dict(declared)
            if declared is None:
                return "no_declaration", {"checks": {}}
            if expected is not None and (
                expected.get("revision") != declared.get("revision")
                or expected.get("digest") != declared.get("digest")
                or expected.get("schema_version") != declared.get("schema_version")
            ):
                return "stale", {"declared": dict(declared)}
            ok, checks = caps_mod.validate_remote_caps(
                caps_obj, declared["revision"], declared["digest"], declared["schema_version"]
            )
            if ok:
                view = {
                    "revision": int(declared["revision"]),
                    "digest": str(declared["digest"]),
                    "schema_version": int(declared["schema_version"]),
                }
                self._peer_caps[origin] = dict(view)
                self._caps_pending.pop(origin, None)
                row = self.store.update(
                    origin,
                    caps_conflict=False,
                    caps_verified_revision=view["revision"],
                    caps_verified_digest=view["digest"],
                    caps_verified_schema_version=view["schema_version"],
                )
                self._audit("caps_updated", origin_node_id=origin,
                            revision=view["revision"], caps_digest=view["digest"],
                            caps_schema_version=view["schema_version"])
                self.log(f"[hive] 能力表已更新：{origin[:8]} revision={view['revision']}")
                return "updated", {"checks": checks, "view": view, "row": row}
            self._caps_pending.pop(origin, None)
            row = self.store.update(origin, caps_conflict=True)
            self._audit("caps_conflict", origin_node_id=origin,
                        reason="caps_validation_failed",
                        declared_revision=declared["revision"], checks=checks)
            self.log(f"[hive] 能力表冲突：{origin[:8]} revision={declared['revision']} checks={checks}")
            return "conflict", {"checks": checks, "row": row}

    def _audit(self, event: str, **fields: Any) -> None:
        if self.audit is not None:
            try:
                self.audit.write(event, **fields)
            except Exception:
                pass

    def _bye_suppressed_locked(self, peer_id: str, now_val: int) -> bool:
        until = self._bye_guard_until.get(peer_id)
        if until is None:
            return False
        if now_val >= int(until):
            self._bye_guard_until.pop(peer_id, None)
            return False
        return True

    def is_bye_suppressed(self, peer_id: str, now: Optional[int] = None) -> bool:
        now_val = self.now_fn() if now is None else int(now)
        with self._lock:
            return self._bye_suppressed_locked(peer_id, now_val)

    def _existing_counter(self, row: Optional[Dict[str, Any]]) -> Optional[int]:
        if not row:
            return None
        val = row.get("accepted_counter")
        if _is_int(val):
            return val
        stmt = row.get("statement")
        if isinstance(stmt, dict) and _is_int(stmt.get("counter")):
            return int(stmt["counter"])
        return None

    def merge_envelope(self, envelope_obj: Dict[str, Any], direct_peer_id: Optional[str] = None,
                       now: Optional[int] = None) -> Tuple[str, Optional[Dict[str, Any]]]:
        """收一条 table/sync 信封。返回 (状态, 行)；状态 accepted/duplicate/old_counter/conflict/..."""
        now_val = self.now_fn() if now is None else int(now)
        if not isinstance(envelope_obj, dict):
            return "invalid", None
        hops = envelope_obj.get("hops", 0)
        if not _is_int(hops) or hops < 0 or hops > 2:
            return "hops_exceeded", None
        statement = envelope_obj.get("statement")
        if not isinstance(statement, dict):
            return "invalid", None
        origin = statement.get("origin_node_id")
        if not validate_uuid4(origin):
            return "invalid", None
        if origin == self.self_node_id:
            return "self_statement", None
        trust_rec = self.trust_store.get(origin)
        proof = validate_statement(statement, trust_rec, now=now_val, verify_expired=True)
        if not proof.get("ok"):
            reason = proof.get("reason", "invalid")
            if reason in ("identity_mismatch", "invalid_signature", "fingerprint_mismatch", "unsupported_signature_alg"):
                self._audit("statement_rejected", origin_node_id=origin, reason=reason,
                            direct_peer=direct_peer_id)
            return str(reason), None

        fields = proof["fields"]
        counter = int(fields["counter"])
        with self._lock:
            existing = self.store.get(origin)
            existing_counter = self._existing_counter(existing)
            if existing_counter is not None:
                if counter < existing_counter:
                    return "old_counter", existing
                if counter == existing_counter:
                    try:
                        same = _signed_canon(existing.get("statement") or {}) == _signed_canon(statement)
                    except Exception:
                        same = False
                    if same:
                        return "duplicate", existing
                    if not existing.get("conflict"):
                        existing = self.store.update(origin, conflict=True,
                                                     conflict_counter=counter,
                                                     conflict_at=now_val) or existing
                    self._audit("statement_conflict", origin_node_id=origin, counter=counter)
                    return "conflict", existing

            # 只有直连邻居亲自发来的原声明算 direct；其余都是 relayed。
            # bye 保护窗内的迟到请求/声明仍可入表，但不得把该邻居或经它的中继行翻回 up。
            bye_suppressed = bool(direct_peer_id and self._bye_suppressed_locked(direct_peer_id, now_val))
            is_from_origin = bool(direct_peer_id and direct_peer_id == origin)
            if is_from_origin and hops == 0:
                source = {"kind": "direct", "hops": 0}
                if bye_suppressed:
                    link_status = "down"
                    session_status = "closed"
                else:
                    link_status = "up"
                    session_status = "active"
            else:
                via_hops = max(1, min(2, int(hops) if hops > 0 else 1))
                source = {"kind": "relayed", "via": [direct_peer_id] if direct_peer_id else [], "hops": via_hops}
                link_status = "unknown"
                session_status = "none"
            node_status = ("unknown" if (source["kind"] == "relayed" and bye_suppressed)
                           else fields["node_status"])
            auth_ms = None
            if is_from_origin:
                auth_ms = now_val if not bye_suppressed else (existing or {}).get("last_auth_ms")

            observed_at = envelope_obj.get("observed_at")
            if not _is_int(observed_at) or observed_at <= 0:
                observed_at = now_val
            addrs = list(existing.get("addrs") or []) if existing else []
            ttl_ms = int(proof["ttl_ms"])

            # ---------- 能力表版本合并（v0.3 §5.1） ----------
            prior_caps = self._caps_declared.get(origin)
            if prior_caps is None and existing:
                prior_caps = _caps_summary_from_row(existing)
                if prior_caps is not None:
                    self._caps_declared[origin] = dict(prior_caps)
            declared_caps = _caps_summary_from_fields(fields)
            caps_conflict_flag = bool(existing.get("caps_conflict")) if existing else False
            caps_event: Optional[Tuple[str, Dict[str, Any]]] = None
            accepted_caps: Optional[Dict[str, Any]] = prior_caps
            if declared_caps is not None:
                if prior_caps is None:
                    accepted_caps = dict(declared_caps)
                    self._caps_declared[origin] = dict(declared_caps)
                    self._caps_pending[origin] = dict(declared_caps)
                    caps_event = ("caps_pending", {
                        "revision": declared_caps["revision"],
                        "caps_digest": declared_caps["digest"],
                        "caps_schema_version": declared_caps["schema_version"],
                    })
                elif declared_caps["revision"] > prior_caps["revision"]:
                    accepted_caps = dict(declared_caps)
                    self._caps_declared[origin] = dict(declared_caps)
                    self._caps_pending[origin] = dict(declared_caps)
                    caps_event = ("caps_pending", {
                        "revision": declared_caps["revision"],
                        "previous_revision": prior_caps["revision"],
                        "caps_digest": declared_caps["digest"],
                        "caps_schema_version": declared_caps["schema_version"],
                    })
                elif declared_caps["revision"] < prior_caps["revision"]:
                    accepted_caps = dict(prior_caps)
                    caps_event = ("caps_ignored_old_revision", {
                        "revision": declared_caps["revision"],
                        "accepted_revision": prior_caps["revision"],
                    })
                    self.log(f"[hive] 能力表旧 revision 丢弃：{origin[:8]} "
                             f"声明={declared_caps['revision']} 已接受={prior_caps['revision']}")
                else:
                    accepted_caps = dict(prior_caps)
                    if (declared_caps["digest"] != prior_caps["digest"]
                            or declared_caps["schema_version"] != prior_caps["schema_version"]):
                        caps_conflict_flag = True
                        caps_event = ("caps_conflict", {
                            "reason": "same_revision_diff_digest",
                            "revision": declared_caps["revision"],
                            "declared_digest": declared_caps["digest"],
                            "accepted_digest": prior_caps["digest"],
                        })
                        self.log(f"[hive] 能力表冲突：{origin[:8]} revision={declared_caps['revision']} "
                                 "digest 不一致，不选边")
            verified_caps = self._peer_caps.get(origin)
            row = {
                "node_id": origin,
                "name": fields["name"],
                "addrs": addrs,
                "trust": proof["trust_status"],
                "trust_status": proof["trust_status"],
                "signature_valid": True,
                "identity_verified": bool(proof["identity_verified"]),
                "node_status": node_status,
                "link_status": link_status,
                "session_status": session_status,
                "source": source,
                "statement": copy.deepcopy(statement),
                "observed_at": int(observed_at),
                "received_at": now_val,
                "last_seen_at": now_val,
                "last_auth_ms": auth_ms,
                "local_ttl": ttl_ms,
                "local_expiry": now_val + ttl_ms,
                "accepted_counter": counter,
                "conflict": False,
                "last_statement_received_from": direct_peer_id,
                "last_statement_hops": int(hops),
                "caps_revision": accepted_caps["revision"] if accepted_caps else None,
                "caps_digest": accepted_caps["digest"] if accepted_caps else None,
                "caps_schema_version": accepted_caps["schema_version"] if accepted_caps else None,
                "caps_conflict": bool(caps_conflict_flag),
                "caps_verified_revision": verified_caps["revision"] if verified_caps else None,
                "caps_verified_digest": verified_caps["digest"] if verified_caps else None,
                "caps_verified_schema_version": verified_caps["schema_version"] if verified_caps else None,
            }
            self.store.put(origin, row)
            if caps_event:
                self._audit(caps_event[0], origin_node_id=origin, **caps_event[1])
        self._audit("statement_accepted", origin_node_id=origin, counter=counter,
                    identity_verified=bool(proof["identity_verified"]),
                    trust_status=proof["trust_status"])
        return "accepted", row

    def ensure_peer_placeholder(self, peer_id: str, now: Optional[int] = None,
                                remote_addr: Optional[str] = None,
                                remote_port: Optional[int] = None) -> Optional[Dict[str, Any]]:
        now_val = self.now_fn() if now is None else int(now)
        with self._lock:
            existing = self.store.get(peer_id)
            if existing:
                return existing
            rec = self.trust_store.get(peer_id)
            if not rec:
                return None
            addrs = []
            if rec.get("peer_address") and rec.get("peer_port"):
                addrs.append(f"{rec['peer_address']}:{int(rec['peer_port'])}")
            elif remote_addr and remote_port:
                addrs.append(f"{remote_addr}:{int(remote_port)}")
            row = {
                "node_id": peer_id,
                "name": rec.get("peer_name") or peer_id[:8],
                "addrs": addrs,
                "trust": rec.get("trust_status", "unknown"),
                "trust_status": rec.get("trust_status", "unknown"),
                "signature_valid": None,
                "identity_verified": bool(rec.get("trust_status") == "trusted"),
                "node_status": "unknown",
                "link_status": "up",
                "session_status": "active",
                "source": {"kind": "direct", "hops": 0},
                "statement": None,
                "observed_at": now_val,
                "received_at": now_val,
                "last_seen_at": now_val,
                "last_auth_ms": now_val,
                "local_ttl": None,
                "local_expiry": None,
                "accepted_counter": None,
                "conflict": False,
                "last_statement_received_from": peer_id,
                "last_statement_hops": 0,
                "caps_revision": None,
                "caps_digest": None,
                "caps_schema_version": None,
                "caps_conflict": False,
                "caps_verified_revision": None,
                "caps_verified_digest": None,
                "caps_verified_schema_version": None,
            }
            self.store.put(peer_id, row)
            return row

    def record_peer_traffic(self, peer_id: str, now: Optional[int] = None,
                            remote_addr: Optional[str] = None,
                            remote_port: Optional[int] = None) -> None:
        now_val = self.now_fn() if now is None else int(now)
        with self._lock:
            if self._bye_suppressed_locked(peer_id, now_val):
                return
        row = self.ensure_peer_placeholder(peer_id, now_val, remote_addr, remote_port)
        if not row:
            return
        with self._lock:
            if self._bye_suppressed_locked(peer_id, now_val):
                return
            row = self.store.get(peer_id)
            if not row:
                return
            # 该 peer 行在这次流量之前是否已非 up（含时间观测到的 suspect/down）。
            prev_link = str(row.get("link_status") or "unknown")
            if prev_link != "down":
                auth_ms = row.get("last_auth_ms")
                if auth_ms is None:
                    auth_ms = row.get("last_seen_at")
                if _is_int(auth_ms):
                    age = now_val - int(auth_ms)
                    if age >= 180_000:
                        prev_link = "down"
                    elif age >= 90_000:
                        prev_link = "suspect"
            changes: Dict[str, Any] = {
                "last_seen_at": now_val,
                "last_auth_ms": now_val,
                "link_status": "up",
                "session_status": "active",
            }
            if remote_addr:
                changes["last_remote_addr"] = str(remote_addr)
            if remote_addr and remote_port:
                addr = f"{remote_addr}:{int(remote_port)}"
                addrs = list(row.get("addrs") or [])
                if addr not in addrs:
                    addrs.append(addr)
                changes["addrs"] = addrs
            self.store.update(peer_id, **changes)
            # 非 up → up 且 bye 保护窗已过：按原声明重算经它看的 relayed 行。
            if prev_link != "up" and not self._bye_suppressed_locked(peer_id, now_val):
                self.restore_relays_for(peer_id, now=now_val)

    def record_link_down(self, peer_id: str, now: Optional[int] = None,
                         reason: str = "") -> None:
        now_val = self.now_fn() if now is None else int(now)
        with self._lock:
            if reason == "bye":
                self._bye_guard_until[peer_id] = now_val + BYE_UP_GUARD_MS
            if self.store.get(peer_id):
                self.store.update(peer_id, link_status="down", session_status="closed",
                                  link_down_at=now_val)
            self.mark_relay_down(peer_id)

    def mark_relay_down(self, peer_id: str) -> int:
        """直连邻居 suspect/down（含 bye）时，经它看的 relayed 行立刻置 unknown。"""
        if not isinstance(peer_id, str) or not peer_id:
            return 0
        changed = 0
        with self._lock:
            for row in self.store.all_rows():
                source = row.get("source") or {}
                if source.get("kind") != "relayed":
                    continue
                via = source.get("via") or []
                if not isinstance(via, list):
                    via = [via] if via else []
                if peer_id not in via:
                    continue
                if row.get("node_status") == "unknown" and row.get("link_status") == "unknown":
                    continue
                nid = row.get("node_id")
                if not isinstance(nid, str) or not nid:
                    continue
                self.store.update(nid, node_status="unknown", link_status="unknown")
                changed += 1
        if changed:
            self._audit("relay_down", relay_node_id=peer_id, affected_rows=changed)
        return changed

    def restore_relays_for(self, peer_id: str, now: Optional[int] = None) -> int:
        """中继恢复重算：直连邻居回流已认证流量后，按已接受声明恢复经它看的 relayed 行。

        只救 statement 存在且 local_expiry 未过期的行；声明已过 TTL 的保持 unknown。
        不动 accepted_counter / conflict / last_seen_at / last_auth_ms / seen_map，
        link_status/session_status 对 relayed 行仍为 unknown/none。
        """
        if not isinstance(peer_id, str) or not peer_id:
            return 0
        now_val = self.now_fn() if now is None else int(now)
        changed = 0
        with self._lock:
            for row in self.store.all_rows():
                source = row.get("source") or {}
                if source.get("kind") != "relayed":
                    continue
                via = source.get("via") or []
                if not isinstance(via, list):
                    via = [via] if via else []
                if peer_id not in via:
                    continue
                stmt = row.get("statement")
                if not isinstance(stmt, dict):
                    continue
                local_expiry = row.get("local_expiry")
                if local_expiry is None or now_val >= int(local_expiry):
                    continue
                node_status = stmt.get("node_status")
                if node_status not in NODE_STATUSES:
                    node_status = "unknown"
                if (row.get("node_status") == node_status
                        and row.get("link_status") == "unknown"
                        and row.get("session_status") == "none"):
                    continue
                nid = row.get("node_id")
                if not isinstance(nid, str) or not nid:
                    continue
                self.store.update(nid, node_status=node_status,
                                  link_status="unknown", session_status="none")
                changed += 1
        return changed

    def apply_seen_rollback(self, seen: Any) -> bool:
        """服务层持有 counter；本方法只保留给测试/扩展。"""
        return False

    def effective_rows(self, now: Optional[int] = None) -> List[Dict[str, Any]]:
        now_val = self.now_fn() if now is None else int(now)
        with self._lock:
            rows = self.store.all_rows()

        def _computed_direct_link(row: Dict[str, Any]) -> str:
            if row.get("link_status") == "down":
                return "down"
            auth_ms = row.get("last_auth_ms") or row.get("last_seen_at")
            if auth_ms is None:
                return str(row.get("link_status") or "unknown")
            age = now_val - int(auth_ms)
            if age >= 180_000:
                return "down"
            if age >= 90_000:
                return "suspect"
            if row.get("last_auth_ms") is not None:
                return "up"
            return str(row.get("link_status") or "unknown")

        # 直连邻居链路变 suspect/down 时，经它看的 relayed 行立刻置 unknown。
        relay_dead: Dict[str, str] = {}
        for row in rows:
            if row.get("node_id") == self.self_node_id:
                continue
            source = row.get("source") or {}
            if source.get("kind") != "direct":
                continue
            nid = row.get("node_id")
            if not isinstance(nid, str) or not nid:
                continue
            link = _computed_direct_link(row)
            if link in ("suspect", "down"):
                relay_dead[nid] = link
        if relay_dead:
            changed = False
            for peer_id in relay_dead:
                if self.mark_relay_down(peer_id) > 0:
                    changed = True
            if changed:
                with self._lock:
                    rows = self.store.all_rows()

        out: List[Dict[str, Any]] = []
        for row in rows:
            if row.get("node_id") == self.self_node_id:
                continue
            r = copy.deepcopy(row)
            node_id = r["node_id"]
            rec = self.trust_store.get(node_id)
            if rec:
                r["trust_status"] = rec.get("trust_status", "unknown")
                r["trust"] = r["trust_status"]
                stmt = r.get("statement")
                stmt_fp = stmt.get("key_fingerprint") if isinstance(stmt, dict) else None
                if stmt_fp is None and isinstance(stmt, dict) and isinstance(stmt.get("identity_public_key"), str):
                    try:
                        _p, _d, stmt_fp = parse_public_key_b64(stmt["identity_public_key"])
                    except Exception:
                        stmt_fp = None
                r["identity_verified"] = bool(
                    rec.get("trust_status") == "trusted"
                    and stmt_fp is not None
                    and stmt_fp == rec.get("key_fingerprint")
                )
            else:
                r["trust_status"] = r.get("trust_status", "unknown")
                r["trust"] = r["trust_status"]
                r["identity_verified"] = False

            r.setdefault("caps_revision", None)
            r.setdefault("caps_digest", None)
            r.setdefault("caps_schema_version", None)
            r.setdefault("caps_conflict", False)
            r.setdefault("caps_verified_revision", None)
            r.setdefault("caps_verified_digest", None)
            r.setdefault("caps_verified_schema_version", None)

            local_expiry = r.get("local_expiry")
            if local_expiry is not None and now_val >= int(local_expiry):
                r["node_status"] = "unknown"
                r["statement_fresh"] = False
            else:
                r["statement_fresh"] = local_expiry is not None

            source = r.get("source") or {}
            if source.get("kind") != "direct":
                r["link_status"] = "unknown"
                r["session_status"] = "none"
                via = source.get("via") or []
                if not isinstance(via, list):
                    via = [via] if via else []
                if any(v in relay_dead for v in via):
                    r["node_status"] = "unknown"
            else:
                if r.get("link_status") == "down":
                    pass
                else:
                    auth_ms = r.get("last_auth_ms") or r.get("last_seen_at")
                    if auth_ms is not None:
                        age = now_val - int(auth_ms)
                        if age >= 180_000:
                            r["link_status"] = "down"
                            r["session_status"] = "closed"
                        elif age >= 90_000:
                            r["link_status"] = "suspect"
                        elif r.get("last_auth_ms") is not None:
                            r["link_status"] = "up"
            out.append(r)
        out.sort(key=lambda r: r["node_id"])
        return out

    def seen_map(self, own_counter: Optional[int] = None) -> Dict[str, int]:
        result: Dict[str, int] = {}
        if own_counter is not None:
            result[self.self_node_id] = int(own_counter)
        for row in self.store.all_rows():
            nid = row.get("node_id")
            c = self._existing_counter(row)
            if nid and c is not None:
                result[nid] = max(int(result.get(nid, -1)), int(c))
        return result

    def update_addrs_from_discovery(self, discovered: List[Dict[str, Any]]) -> None:
        by_id = {d.get("node_id"): d for d in discovered if isinstance(d, dict)}
        for row in self.store.all_rows():
            d = by_id.get(row.get("node_id"))
            if d and d.get("address") and d.get("port"):
                addr = f"{d['address']}:{d['port']}"
                if addr not in (row.get("addrs") or []):
                    self.store.update(row["node_id"], addrs=[addr])

    def all_rows_for_sync(self) -> List[Dict[str, Any]]:
        return self.store.all_rows()