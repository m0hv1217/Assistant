# -*- coding: utf-8 -*-
"""HiveLink v0 向量与纯逻辑自测。

输出：
  PASS <编号> <说明>
  FAIL <编号> <说明>
  SELFTEST PASS=<n> FAIL=<m>
退出码 0/1。测试产生的临时文件只放在 .dsh-dev/hive-a/ 下并在结束时清理。
"""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive  # noqa: F401,E402
from hive import jcs  # noqa: E402
from hive import caps as caps_mod  # noqa: E402
from hive import client as client_mod  # noqa: E402
from hive import ops as ops_mod  # noqa: E402
from hive.admin import (  # noqa: E402
    ADMIN_PAGE, _AdminHandler, _ops_detail, _ops_http_status, _pump_download,
    start_admin_server,
)
from hive import identity as ident_mod  # noqa: E402
from hive import pairing as pairing_mod  # noqa: E402
from hive import wire as wire_mod  # noqa: E402
from hive.discovery import (  # noqa: E402
    Discovery,
    get_broadcast_targets,
    make_announce,
    parse_announce,
)
from hive.server import HiveService  # noqa: E402
import hive.server as server_mod  # noqa: E402
from hive.store import (  # noqa: E402
    AuditLog,
    CounterStore,
    NodeStore,
    TrustStore,
    atomic_write_bytes,
    atomic_write_json,
    resolve_data_dir,
)
from hive.table import (  # noqa: E402
    NodeTable,
    sign_statement,
    validate_statement,
)

VECTORS = ROOT / "hive" / "vectors"
BASE_TMP = ROOT / ".dsh-dev" / "hive-a"


class Suite:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.rows: List[Tuple[bool, str, str, str]] = []

    def check(self, cid: str, desc: str, ok: Any, detail: str = "") -> bool:
        good = bool(ok)
        if good:
            self.passed += 1
            print(f"PASS {cid} {desc}", flush=True)
        else:
            self.failed += 1
            print(f"FAIL {cid} {desc}" + (f" — {detail}" if detail else ""), flush=True)
        self.rows.append((good, cid, desc, detail))
        return good

    def run(self, cid: str, desc: str, fn: Callable[[], Any]) -> Any:
        try:
            res = fn()
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], bool):
                return self.check(cid, desc, res[0], str(res[1]))
            return self.check(cid, desc, res)
        except Exception as exc:
            import traceback
            self.check(cid, desc, False, f"{type(exc).__name__}: {exc}")
            return False


def _expect_raises(fn: Callable[[], Any], exc_types) -> bool:
    try:
        fn()
        return False
    except exc_types:
        return True
    except Exception:
        return False


def _trust_rec(identity: ident_mod.Identity, status: str = "trusted") -> Dict[str, Any]:
    return {
        "peer_node_id": identity.node_id,
        "peer_identity_public_key": identity.identity_public_key,
        "key_fingerprint": identity.key_fingerprint,
        "trust_status": status,
        "paired_at": wire_mod.now_ms(),
        "key_version": identity.key_version,
        "allowed_ops": [],
        "revoked_at": None,
        "peer_name": identity.name,
        "peer_certificate_pem": identity.cert_pem,
    }




def _ops_envelope(body: Dict[str, Any]) -> bytes:
    return json.dumps(
        {"proto": "hive/0.1", "message_id": "ops-test", "created_at": 1, "body": body},
        ensure_ascii=False,
    ).encode("utf-8")


def _ops_error_envelope(code: str, message: str = "test") -> bytes:
    return json.dumps(
        {"proto": "hive/0.1", "message_id": "ops-test", "created_at": 1,
         "error": {"code": code, "message": message, "retryable": False}},
        ensure_ascii=False,
    ).encode("utf-8")


def _admin_http(port: int, path: str) -> Tuple[int, Dict[str, str], bytes]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read()
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, headers, exc.read()


class _FakeAudit:
    def __init__(self):
        self.rows: List[Tuple[str, Dict[str, Any]]] = []

    def write(self, event: str, **fields: Any) -> None:
        self.rows.append((event, dict(fields)))


class _FakeTrustStore:
    def __init__(self, records: Dict[str, Dict[str, Any]]):
        self._records = records

    def get(self, nid: str):
        rec = self._records.get(nid)
        return dict(rec) if rec else None


class _FakeOpsServer:
    def __init__(self, trusted_ids: List[str]):
        self.audit = _FakeAudit()
        self.identity = object()
        self.connections = None
        self.trust_store = _FakeTrustStore(
            {nid: {"peer_node_id": nid, "trust_status": "trusted"} for nid in trusted_ids}
        )
        self.table = None

    def _resolve_peer_endpoint(self, peer_id: str):
        if peer_id in self.trust_store._records:
            return ("127.0.0.1", 19999)
        return (None, None)

    def get_nodes_view(self):
        return []


class _FakeHiveClient:
    def __init__(self, response=None, error=None, whoami=None, caps=None):
        self.response = response
        self.error = error
        self.whoami_body = whoami
        self.caps_body = caps
        self.calls: List[Dict[str, Any]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def request_raw(self, method, path, body=None, timeout=None, headers=None, wrap_envelope=False):
        self.calls.append({"method": method, "path": path, "body": body,
                           "timeout": timeout, "headers": headers})
        if self.error is not None:
            raise self.error
        return self.response

    def request_raw_headers(self, method, path, body=None, timeout=None, headers=None,
                            wrap_envelope=False):
        self.calls.append({"method": method, "path": path, "body": body,
                           "timeout": timeout, "headers": headers, "raw_headers": True})
        if self.error is not None:
            raise self.error
        return self.response

    def whoami(self):
        if self.whoami_body is None:
            raise wire_mod.HiveError("unreachable", "no whoami")
        return self.whoami_body

    def caps(self):
        return self.caps_body


def main() -> int:
    BASE_TMP.mkdir(parents=True, exist_ok=True)
    suite = Suite()
    with tempfile.TemporaryDirectory(prefix="selftest-", dir=str(BASE_TMP)) as td:
        tmp = Path(td)

        # ============ JCS ============
        stmt_vec = json.loads((VECTORS / "statement.json").read_text(encoding="utf-8"))
        caps_vec = json.loads((VECTORS / "caps.json").read_text(encoding="utf-8"))

        suite.run("JCS-1", "JCS(statement.json) 逐字节等于 statement_canon.bin（360B）",
                  lambda: (jcs.dumps(stmt_vec) == (VECTORS / "statement_canon.bin").read_bytes()
                           and len(jcs.dumps(stmt_vec)) == 360))
        suite.run("JCS-2", "JCS(caps.json) 逐字节等于 caps_canon.bin（655B）",
                  lambda: (jcs.dumps(caps_vec) == (VECTORS / "caps_canon.bin").read_bytes()
                           and len(jcs.dumps(caps_vec)) == 655))

        def _utf16_sort():
            got = jcs.dumps({"\ue000": 1, "\U0001F600": 2})
            want = ('{"' + "\U0001F600" + '":2,"' + "\ue000" + '":1}').encode("utf-8")
            return got == want, got.decode("utf-8")
        suite.run("JCS-3", "对象键按 UTF-16 码元排序（非码点排序）", _utf16_sort)

        def _escape_checks():
            got = jcs.dumps({"s": 'a"\\\b\f\n\r\t\x01é'})
            want = '{"s":"a\\"\\\\\\b\\f\\n\\r\\t\\u0001é"}'.encode("utf-8")
            return got == want, got.decode("utf-8")
        suite.run("JCS-4", "最小转义：引号/反斜杠/控制字符，非 ASCII 直接 UTF-8", _escape_checks)

        suite.run("JCS-5", "禁止浮点/NaN/重复键/越界整数",
                  lambda: all([
                      _expect_raises(lambda: jcs.loads('{"a":1.0}'), ValueError),
                      _expect_raises(lambda: jcs.loads('{"a":NaN}'), ValueError),
                      _expect_raises(lambda: jcs.loads('{"a":1,"a":2}'), ValueError),
                      _expect_raises(lambda: jcs.dumps(jcs.MAX_SAFE_INTEGER + 1), ValueError),
                  ]))

        # ============ 附录 F 向量 ============
        pub_der = (VECTORS / "testpub.der").read_bytes()
        pub_key = __import__("cryptography.hazmat.primitives.serialization", fromlist=["load_der_public_key"]).load_der_public_key(pub_der)
        sig_der = (VECTORS / "sig.der").read_bytes()
        sig_input = (VECTORS / "sig_input.bin").read_bytes()
        sig_b64 = ident_mod.b64e(sig_der)
        expected_fp = "sha256:faa470e01a46b2d836fe7ef4f541b155560524a98cffbdebaaf171aedb17c489"
        suite.run("VEC-1", "测试公钥 SPKI 指纹 = 附录 F 值",
                  lambda: ident_mod.fingerprint_from_spki_der(pub_der) == expected_fp)
        suite.run("VEC-2", "文档签名用文档公钥验签通过（域标识+canon）",
                  lambda: (ident_mod.verify_bytes(pub_key, sig_der, sig_input)
                           and ident_mod.verify_statement_fields_b64(pub_key, stmt_vec, sig_b64)))
        suite.run("VEC-3", "去掉域标识（只对 canon 验签）被拒",
                  lambda: not ident_mod.verify_bytes(pub_key, sig_der, jcs.dumps(stmt_vec)))
        suite.run("VEC-4", "篡改声明一个字段被拒",
                  lambda: (lambda s: (s.__setitem__("name", "篡改"), not ident_mod.verify_statement_fields_b64(pub_key, s, sig_b64))[1])(copy.deepcopy(stmt_vec)))
        pub_b = __import__("cryptography.hazmat.primitives.serialization", fromlist=["load_der_public_key"]).load_der_public_key((VECTORS / "testpub_b.der").read_bytes())
        suite.run("VEC-5", "换公钥验签被拒",
                  lambda: not ident_mod.verify_statement_fields_b64(pub_b, stmt_vec, sig_b64))
        suite.run("VEC-6", "非白名单 signature_alg 被拒",
                  lambda: validate_statement({
                      **stmt_vec,
                      "identity_public_key": ident_mod.b64e(pub_der),
                      "key_fingerprint": expected_fp,
                      "signature_alg": "rsa-pss-sha256",
                      "signature": sig_b64,
                  }, trust_record=None, now=1797400001000, verify_expired=False).get("reason") == "unsupported_signature_alg")
        suite.run("VEC-7", "caps_digest 重算一致 = 附录 B 值",
                  lambda: caps_mod.compute_caps_digest(caps_vec) == stmt_vec["caps_digest"]
                  and caps_mod.compute_caps_digest(caps_vec) == "sha256:accdfcd1b6b35f9a6f520318976f04d0434ab3eefcfbc0ccb1eca936e1f83260")
        sas_ctx = {
            "proto": "hive/0.1",
            "pair_id": "c2a1f0e3-5b6d-4a7c-8e9f-0a1b2c3d4e5f",
            "a_node_id": "6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01",
            "b_node_id": "0a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
            "a_key_fingerprint": expected_fp,
            "b_key_fingerprint": "sha256:cdfd13b9a58aa1bfddea2c955db8755cd1094f19c9a2bb9611d02f7e70c5fc97",
            "nonce_a": "00112233445566778899aabbccddeeff",
            "nonce_b": "ffeeddccbbaa99887766554433221100",
        }
        suite.run("VEC-8", "SAS 向量 = 49A0-1CB0（前 8 hex 4-4 大写）",
                  lambda: pairing_mod.compute_sas(sas_ctx) == "49A0-1CB0"
                  and hashlib.sha256(jcs.dumps(sas_ctx)).hexdigest().startswith("49a01cb0"))

        # ============ 身份与证书 ============
        id_a_dir = tmp / "id_a"; id_b_dir = tmp / "id_b"
        id_a = ident_mod.load_or_create_identity(id_a_dir, name_override="测试A")
        id_b = ident_mod.load_or_create_identity(id_b_dir, name_override="测试B")
        suite.run("ID-1", "node_id=UUIDv4 / boot_id=32hex / key_version=1 / key_storage",
                  lambda: ident_mod.validate_uuid4(id_a.node_id)
                  and bool(re.fullmatch(r"[0-9a-f]{32}", id_a.boot_id))
                  and id_a.key_version == 1 and id_a.key_storage == "software_file")
        suite.run("ID-2", "key_fingerprint 与公钥自洽 + 界面 4-4 显示规则",
                  lambda: ident_mod.fingerprint_from_spki_der(ident_mod.spki_der_from_private_key(id_a.private_key)) == id_a.key_fingerprint
                  and re.fullmatch(r"[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}", ident_mod.display_fingerprint(id_a.key_fingerprint)) is not None)

        def _cert_attrs():
            from cryptography import x509
            from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
            c = id_a.certificate
            cn = c.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            bc_ext = c.extensions.get_extension_for_class(x509.BasicConstraints)
            ku_ext = c.extensions.get_extension_for_class(x509.KeyUsage)
            eku_ext = c.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
            bc = bc_ext.value; ku = ku_ext.value; eku = eku_ext.value
            nb = getattr(c, "not_valid_before_utc", None) or c.not_valid_before
            na = getattr(c, "not_valid_after_utc", None) or c.not_valid_after
            days = (na - nb).total_seconds() / 86400.0
            ok = (len(cn) == 1 and cn[0].value == id_a.node_id and bc.ca is False
                  and ku.digital_signature is True and bc_ext.critical and ku_ext.critical
                  and ExtendedKeyUsageOID.SERVER_AUTH in eku and ExtendedKeyUsageOID.CLIENT_AUTH in eku
                  and 19 * 365 <= days <= 21 * 365)
            return ok, f"days={days:.1f}"
        suite.run("ID-3", "自签 X.509：CN=node_id、CA=FALSE、digitalSignature、serverAuth+clientAuth、约20年", _cert_attrs)

        def _public_private_boundary():
            raw_json = (id_a_dir / "identity.json").read_text(encoding="utf-8")
            meta = json.loads(raw_json)
            forbidden = ("BEGIN PRIVATE KEY", "END PRIVATE KEY")
            priv_pem = (id_a_dir / "identity_key.pem").read_text(encoding="utf-8")
            body = "".join(x.strip() for x in priv_pem.splitlines() if not x.startswith("-----"))
            sample = body[:44]
            ok = ("node_id" in meta and "key_fingerprint" in meta and "identity_public_key" in meta
                  and "key_storage" in meta and "boot_id" not in meta
                  and all(x not in raw_json for x in forbidden) and sample not in raw_json
                  and sample not in repr(id_a) and sample not in json.dumps(id_a.public_dict())
                  and "BEGIN PRIVATE KEY" in priv_pem)
            return ok
        suite.run("ID-4", "identity.json/公开对象/repr 无私钥；boot_id 不落盘", _public_private_boundary)

        def _reload_identity():
            before_key = (id_a_dir / "identity_key.pem").read_bytes()
            before_cert = (id_a_dir / "identity_cert.pem").read_bytes()
            again = ident_mod.load_or_create_identity(id_a_dir)
            after_key = (id_a_dir / "identity_key.pem").read_bytes()
            after_cert = (id_a_dir / "identity_cert.pem").read_bytes()
            return (again.node_id == id_a.node_id and again.key_fingerprint == id_a.key_fingerprint
                    and before_key == after_key and before_cert == after_cert
                    and again.boot_id != id_a.boot_id)
        suite.run("ID-5", "重启加载：node_id/指纹/密钥/证书不变，boot_id 每启动换新", _reload_identity)

        def _cert_reissue():
            from cryptography import x509
            from cryptography.hazmat.primitives import serialization
            old_pem = (id_a_dir / "identity_cert.pem").read_bytes()
            before_fp = ident_mod.fingerprint_from_cert_der(
                x509.load_pem_x509_certificate(old_pem).public_bytes(serialization.Encoding.DER))
            cert2 = ident_mod.reissue_certificate(id_a)
            after_pem = (id_a_dir / "identity_cert.pem").read_bytes()
            after_fp = ident_mod.fingerprint_from_cert_der(
                x509.load_pem_x509_certificate(after_pem).public_bytes(serialization.Encoding.DER))
            return before_fp == after_fp == id_a.key_fingerprint and old_pem != after_pem
        suite.run("ID-6", "同一密钥重签证书：证书字节变、SPKI 指纹不变", _cert_reissue)

        def _chmod_contract():
            id_src = (ROOT / "hive" / "identity.py").read_text(encoding="utf-8")
            st_src = (ROOT / "hive" / "store.py").read_text(encoding="utf-8")
            return ("0o600" in id_src and "chmod_private" in id_src
                    and "os.chmod" in st_src and "0o600" in st_src
                    and "Windows" in st_src)
        suite.run("ID-7", "保留 chmod(0o600) 调用并注明 Windows 无实际权限效果", _chmod_contract)

        # ============ 能力表 ============
        def _caps_build():
            c = caps_mod.build_caps(1)
            ok = (c["caps_schema_version"] == 1 and c["caps_revision"] >= 1
                  and c["services"]["ui.display"]["state"] == "available"
                  and isinstance(c["limits"], dict)
                  and c["caps_digest"] == caps_mod.compute_caps_digest(c)
                  and caps_mod.verify_caps_digest(c))
            c2 = copy.deepcopy(c); c2["caps_digest"] = "sha256:" + "0" * 64
            return ok and not caps_mod.verify_caps_digest(c2)
        suite.run("CAPS-1", "能力表含 ui.display=available、limits、可复算 caps_digest", _caps_build)
        def _caps_revision_param():
            c7 = caps_mod.build_caps(7)
            bad = _expect_raises(lambda: caps_mod.build_caps(0), ValueError)
            return (c7["caps_revision"] == 7 and caps_mod.verify_caps_digest(c7)
                    and c7["caps_digest"] != caps_mod.build_caps(1)["caps_digest"] and bad)
        suite.run("CAPS-2", "build_caps(revision) 支持 >1 的 revision 且拒绝 0", _caps_revision_param)

        # ============ 计数器 ============
        cnt_dir = tmp / "counter"; cnt_dir.mkdir()
        suite.run("CNT-1", "counter.json 原子递增并跨重启持久", lambda: (lambda c1: (lambda a, b: a == 1 and b == 2 and CounterStore(cnt_dir, "n").current == 2)(c1.next(), c1.next()))(CounterStore(cnt_dir, "n")))
        def _counter_concurrent():
            d = tmp / "counter2"; d.mkdir()
            c = CounterStore(d, "n")
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                vals = list(ex.map(lambda _i: c.next(), range(18)))
            return len(set(vals)) == 18 and min(vals) == 1 and max(vals) == 18 and CounterStore(d, "n").current == 18
        suite.run("CNT-2", "并发下一 counter 串行唯一、不重复", _counter_concurrent)
        def _counter_max_backup():
            d = tmp / "counter3"; d.mkdir()
            (d / "counter.json").write_text('{"counter": 2}', encoding="utf-8")
            (d / "counter.json.bak").write_text('{"counter": 7}', encoding="utf-8")
            return CounterStore(d).current == 7
        suite.run("CNT-3", "启动取 counter 主文件/备份最大值", _counter_max_backup)
        def _counter_corrupt():
            d = tmp / "counter4"; d.mkdir()
            (d / "counter.json").write_text("not-json", encoding="utf-8")
            return _expect_raises(lambda: CounterStore(d), RuntimeError)
        suite.run("CNT-4", "counter 文件损坏时拒绝归零", _counter_corrupt)

        # ============ 声明签名与节点表 ============
        caps_obj = caps_mod.build_caps(1)
        stmt_a = sign_statement(id_a, caps_obj, id_a.boot_id, "ready", 5, name="测试A",
                                issued_at=1797400000000, expires_at=1797400300000)
        stmt_b_trusted = _trust_rec(id_a, "trusted")
        def _stmt_valid():
            p = validate_statement(stmt_a, stmt_b_trusted, now=1797400001000)
            return p.get("ok") and p.get("signature_valid") and p.get("identity_verified") and p.get("trust_status") == "trusted"
        suite.run("ST-1", "自签声明验签通过（已信任：三字段为 true/true/trusted）", _stmt_valid)
        def _stmt_tamper():
            s = copy.deepcopy(stmt_a); s["name"] = "篡改"
            return validate_statement(s, stmt_b_trusted, now=1797400001000).get("reason") == "invalid_signature"
        suite.run("ST-2", "声明改一个字节 -> invalid_signature", _stmt_tamper)
        suite.run("ST-3", "缺签名字段/外层字段 -> 拒收",
                  lambda: not validate_statement({"origin_node_id": id_a.node_id}, None, now=1797400001000).get("ok"))
        def _stmt_bad_alg():
            s = copy.deepcopy(stmt_a); s["signature_alg"] = "ed25519"
            return validate_statement(s, stmt_b_trusted, now=1797400001000).get("reason") == "unsupported_signature_alg"
        suite.run("ST-4", "signature_alg 非白名单 -> 拒收", _stmt_bad_alg)
        def _stmt_fp_mismatch():
            s = copy.deepcopy(stmt_a); s["key_fingerprint"] = "sha256:" + "1" * 64
            return validate_statement(s, None, now=1797400001000).get("reason") == "fingerprint_mismatch"
        suite.run("ST-5", "key_fingerprint 与 identity_public_key 不自洽 -> 拒收", _stmt_fp_mismatch)
        def _stmt_expired():
            s = sign_statement(id_a, caps_obj, id_a.boot_id, "ready", 6,
                               issued_at=1797399000000, expires_at=1797399300000)
            return validate_statement(s, stmt_b_trusted, now=1797400000000).get("reason") == "expired"
        suite.run("ST-6", "过期声明 -> expired（不入表）", _stmt_expired)
        def _stmt_trusted_key_mismatch():
            s = sign_statement(id_b, caps_obj, id_b.boot_id, "ready", 1)
            return validate_statement(s, _trust_rec(id_a, "trusted"), now=wire_mod.now_ms()).get("reason") == "identity_mismatch"
        suite.run("ST-7", "已信任节点换公钥（即使自签有效）-> identity_mismatch", _stmt_trusted_key_mismatch)
        def _stmt_unknown():
            s = sign_statement(id_b, caps_obj, id_b.boot_id, "ready", 1)
            p = validate_statement(s, None, now=wire_mod.now_ms())
            return p.get("ok") and p.get("signature_valid") and not p.get("identity_verified") and p.get("trust_status") == "unknown"
        suite.run("ST-8", "未知节点：signature_valid=true / identity_verified=false / trust=unknown", _stmt_unknown)
        def _stmt_ttl_clamp():
            now = wire_mod.now_ms()
            s = sign_statement(id_a, caps_obj, id_a.boot_id, "ready", 9, issued_at=now, expires_at=now + 1_000_000)
            p = validate_statement(s, stmt_b_trusted, now=now)
            return p.get("ok") and p.get("ttl_ms") == 300_000
        suite.run("ST-9", "local_ttl = min(expires_at-issued_at, 300000)", _stmt_ttl_clamp)

        # 节点表合并 / 冲突 / TTL / 链路
        tbl_dir = tmp / "table"; tbl_dir.mkdir()
        trust = TrustStore(tbl_dir)
        trust.upsert_trusted(_trust_rec(id_b, "trusted"))
        nstore = NodeStore(tbl_dir)
        audit = AuditLog(tbl_dir)
        table = NodeTable(id_a.node_id, nstore, trust, audit=audit, now_fn=wire_mod.now_ms)
        now_ms_v = 1797400000000
        sb1 = sign_statement(id_b, caps_obj, id_b.boot_id, "ready", 1, name="B1",
                             issued_at=now_ms_v, expires_at=now_ms_v + 300_000)
        def _merge_direct():
            status, row = table.merge_envelope({"statement": sb1, "relayed_by": id_b.node_id, "hops": 0,
                                                "observed_at": now_ms_v, "source_node_id": id_b.node_id},
                                               direct_peer_id=id_b.node_id, now=now_ms_v)
            return (status == "accepted" and row and row["signature_valid"] is True
                    and row["identity_verified"] is True and row["trust_status"] == "trusted"
                    and row["source"]["kind"] == "direct")
        suite.run("NT-1", "直连声明入表且三字段分离", _merge_direct)
        suite.run("NT-2", "篡改声明被拒收、计数器不变",
                  lambda: (table.merge_envelope({"statement": {**sb1, "name": "X"}, "hops": 0},
                                                direct_peer_id=id_b.node_id, now=now_ms_v)[0] == "invalid_signature"
                           and nstore.get(id_b.node_id)["accepted_counter"] == 1))
        sb_old = sign_statement(id_b, caps_obj, id_b.boot_id, "ready", 0, name="Old",
                                issued_at=now_ms_v, expires_at=now_ms_v + 300_000)
        suite.run("NT-3", "旧 counter 被忽略",
                  lambda: table.merge_envelope({"statement": sb_old, "hops": 0}, direct_peer_id=id_b.node_id,
                                               now=now_ms_v)[0] == "old_counter")
        suite.run("NT-4", "同 counter 同内容 -> duplicate",
                  lambda: table.merge_envelope({"statement": sb1, "hops": 0}, direct_peer_id=id_b.node_id,
                                               now=now_ms_v)[0] == "duplicate")
        sb1_conflict = sign_statement(id_b, caps_obj, id_b.boot_id, "ready", 1, name="B1-conflict",
                                      issued_at=now_ms_v + 1, expires_at=now_ms_v + 300_001)
        def _conflict():
            st, row = table.merge_envelope({"statement": sb1_conflict, "hops": 0},
                                           direct_peer_id=id_b.node_id, now=now_ms_v)
            row2 = nstore.get(id_b.node_id)
            return st == "conflict" and row2.get("conflict") is True and row2["statement"]["name"] == "B1"
        suite.run("NT-5", "同 counter 异内容 -> conflict，不选边、保留原声明", _conflict)
        sb2 = sign_statement(id_b, caps_obj, id_b.boot_id, "ready", 2, name="B2",
                             issued_at=now_ms_v, expires_at=now_ms_v + 300_000)
        def _higher():
            st, row = table.merge_envelope({"statement": sb2, "hops": 0}, direct_peer_id=id_b.node_id, now=now_ms_v)
            row2 = nstore.get(id_b.node_id)
            return st == "accepted" and row2["accepted_counter"] == 2 and row2["statement"]["name"] == "B2"
        suite.run("NT-6", "更高 counter 胜出并更新行", _higher)
        # 未知节点 C（经 B 转告 hops=1）
        c_dir = tmp / "id_c"; id_c = ident_mod.load_or_create_identity(c_dir, name_override="C")
        sc1 = sign_statement(id_c, caps_obj, id_c.boot_id, "ready", 1, name="C1",
                             issued_at=now_ms_v, expires_at=now_ms_v + 300_000)
        def _relayed_unknown():
            st, row = table.merge_envelope({"statement": sc1, "relayed_by": id_b.node_id, "hops": 1,
                                            "source_node_id": id_b.node_id},
                                           direct_peer_id=id_b.node_id, now=now_ms_v)
            return (st == "accepted" and row["signature_valid"] is True
                    and row["identity_verified"] is False and row["trust_status"] == "unknown"
                    and row["source"]["kind"] == "relayed" and row["source"]["hops"] == 1
                    and trust.get(id_c.node_id) is None)
        suite.run("NT-7", "未知节点经转告入表：不自动信任、三字段分离", _relayed_unknown)
        suite.run("NT-8", "hops>2 声明被拒",
                  lambda: table.merge_envelope({"statement": sc1, "hops": 3}, direct_peer_id=id_b.node_id,
                                               now=now_ms_v)[0] == "hops_exceeded")
        def _ttl_expire():
            s_ttl = sign_statement(id_c, caps_obj, id_c.boot_id, "ready", 2, name="C2",
                                   issued_at=now_ms_v, expires_at=now_ms_v + 10_000)
            table.merge_envelope({"statement": s_ttl, "relayed_by": id_b.node_id, "hops": 1},
                                 direct_peer_id=id_b.node_id, now=now_ms_v)
            rows = table.effective_rows(now=now_ms_v + 10_001)
            row = [r for r in rows if r["node_id"] == id_c.node_id][0]
            return row["node_status"] == "unknown" and row["statement_fresh"] is False
        suite.run("NT-9", "本机 TTL 到期后 node_status=unknown", _ttl_expire)
        def _link_states():
            # B 直连行 last_auth_ms = now_ms_v
            r90 = [r for r in table.effective_rows(now=now_ms_v + 90_001) if r["node_id"] == id_b.node_id][0]
            r180 = [r for r in table.effective_rows(now=now_ms_v + 180_001) if r["node_id"] == id_b.node_id][0]
            return r90["link_status"] == "suspect" and r180["link_status"] == "down"
        suite.run("NT-10", "本机链路观测：90s 无流量 suspect，180s down", _link_states)

        # ============ 能力表版本合并（v0.3 §5.1） ============
        cap_dir = tmp / "caps_merge"; cap_dir.mkdir()
        cap_trust = TrustStore(cap_dir)
        cap_trust.upsert_trusted(_trust_rec(id_b, "trusted"))
        cap_nstore = NodeStore(cap_dir)
        cap_audit = AuditLog(cap_dir)
        cap_table = NodeTable(id_a.node_id, cap_nstore, cap_trust, audit=cap_audit,
                              log=lambda _m: None)
        caps_rev1 = caps_mod.build_caps(1)
        caps_rev2 = caps_mod.build_caps(2)
        caps_rev2_alt = copy.deepcopy(caps_rev2)
        caps_rev2_alt["limits"]["max_table_hops"] = 1
        caps_rev2_alt["caps_digest"] = caps_mod.compute_caps_digest(caps_rev2_alt)
        caps_rev3 = caps_mod.build_caps(3)
        caps_rev4 = caps_mod.build_caps(4)

        def _merge_cap(counter, caps_for_stmt):
            stmt = sign_statement(id_b, caps_for_stmt, id_b.boot_id, "ready", counter,
                                  name="CapB", issued_at=now_ms_v,
                                  expires_at=now_ms_v + 300_000)
            return cap_table.merge_envelope(
                {"statement": stmt, "relayed_by": id_b.node_id, "hops": 0,
                 "observed_at": now_ms_v, "source_node_id": id_b.node_id},
                direct_peer_id=id_b.node_id, now=now_ms_v)

        def _caps_merge_branches():
            st1, _ = _merge_cap(1, caps_rev1)
            pend1 = cap_table.pending_caps(id_b.node_id)
            st_a1, _ = cap_table.apply_caps(id_b.node_id, caps_rev1)
            view1 = cap_table.peer_caps(id_b.node_id) or {}
            st2, _ = _merge_cap(2, caps_rev2)
            pend2 = cap_table.pending_caps(id_b.node_id)
            st_a2, _ = cap_table.apply_caps(id_b.node_id, caps_rev2)
            view2 = cap_table.peer_caps(id_b.node_id) or {}
            # 更小 revision：声明按 counter 入表，但能力表部分丢弃不覆盖
            st3, _ = _merge_cap(3, caps_rev1)
            row3 = cap_nstore.get(id_b.node_id)
            # 同 revision 同 digest：忽略重复
            st4, _ = _merge_cap(4, caps_rev2)
            row4 = cap_nstore.get(id_b.node_id)
            pend4 = cap_table.pending_caps(id_b.node_id)
            # 同 revision 异 digest：标冲突、不选边
            st5, _ = _merge_cap(5, caps_rev2_alt)
            row5 = cap_nstore.get(id_b.node_id)
            view_now = cap_table.peer_caps(id_b.node_id)
            conds = {
                "st1": st1 == "accepted", "pend1": bool(pend1 and pend1["revision"] == 1),
                "st_a1": st_a1 == "updated",
                "view1": view1.get("revision") == 1,
                "st2": st2 == "accepted", "pend2": bool(pend2 and pend2["revision"] == 2),
                "st_a2": st_a2 == "updated",
                "view2": view2.get("revision") == 2,
                "st3": st3 == "accepted", "row3_counter": row3["accepted_counter"] == 3,
                "row3_caps_rev": row3["caps_revision"] == 2,
                "st4": st4 == "accepted", "row4_caps_rev": row4["caps_revision"] == 2,
                "row4_no_conflict": row4["caps_conflict"] is False, "pend4_none": pend4 is None,
                "st5": st5 == "accepted", "row5_conflict": row5["caps_conflict"] is True,
                "row5_caps_rev": row5["caps_revision"] == 2,
                "view_now": bool(view_now and view_now["revision"] == 2),
            }
            return all(conds.values()), str(conds)
        suite.run("CAPM-1", "caps 合并四分支：更大取回/更小丢弃只看能力表/同 rev 同 digest 忽略/同 rev 异 digest 冲突",
                  _caps_merge_branches)

        def _caps_four_checks():
            d2 = caps_rev2["caps_digest"]
            corrupted = copy.deepcopy(caps_rev2)
            corrupted["services"]["ui.display"]["surface"] = "tampered"
            ok_self, c1 = caps_mod.validate_remote_caps(corrupted, 2, d2, 1)
            ok_diff, c2 = caps_mod.validate_remote_caps(caps_rev2_alt, 2, d2, 1)
            ok_rev, c3 = caps_mod.validate_remote_caps(caps_rev3, 2, caps_rev3["caps_digest"], 1)
            ok_schema, c4 = caps_mod.validate_remote_caps(caps_rev2, 2, d2, 2)
            return (not ok_self and c1["digest_self_consistent"] is False
                    and not ok_diff and c2["digest_self_consistent"] is True
                    and c2["digest_matches_declaration"] is False
                    and not ok_rev and c3["digest_self_consistent"] is True
                    and c3["digest_matches_declaration"] is True
                    and c3["revision_matches_declaration"] is False
                    and not ok_schema and c4["digest_self_consistent"] is True
                    and c4["digest_matches_declaration"] is True
                    and c4["revision_matches_declaration"] is True
                    and c4["schema_matches_declaration"] is False)
        suite.run("CAPM-2", "四项校验逐项可判：自洽/声明 digest/声明 revision/声明 schema", _caps_four_checks)

        def _caps_apply_conflict_and_clear():
            st6, _ = _merge_cap(6, caps_rev3)
            pend6 = cap_table.pending_caps(id_b.node_id)
            st_bad, _ = cap_table.apply_caps(id_b.node_id, caps_rev2, expected=pend6)
            row_bad = cap_nstore.get(id_b.node_id)
            old_view = cap_table.peer_caps(id_b.node_id) or {}
            st7, _ = _merge_cap(7, caps_rev4)
            pend7 = cap_table.pending_caps(id_b.node_id)
            st_ok, _ = cap_table.apply_caps(id_b.node_id, caps_rev4, expected=pend7)
            row_ok = cap_nstore.get(id_b.node_id)
            new_view = cap_table.peer_caps(id_b.node_id) or {}
            audit_txt = (cap_dir / "audit.log").read_text(encoding="utf-8")
            return (st6 == "accepted" and pend6 is not None and pend6["revision"] == 3
                    and st_bad == "conflict" and row_bad["caps_conflict"] is True
                    and row_bad["caps_verified_revision"] == 2
                    and old_view.get("revision") == 2
                    and st7 == "accepted" and pend7 is not None and pend7["revision"] == 4
                    and st_ok == "updated" and row_ok["caps_conflict"] is False
                    and row_ok["caps_verified_revision"] == 4
                    and new_view.get("revision") == 4
                    and '"event":"caps_conflict"' in audit_txt
                    and '"event":"caps_updated"' in audit_txt
                    and '"revision":4' in audit_txt)
        suite.run("CAPM-3", "取回校验失败保留旧值+标冲突+审计；后续合法更高 revision 校验通过后清除冲突",
                  _caps_apply_conflict_and_clear)

        # ============ 中继掉线 / gossip 边界 ============
        relay_dir = tmp / "relay_state"; relay_dir.mkdir()
        id_e_relay = ident_mod.load_or_create_identity(tmp / "id_e_relay", name_override="E")
        id_d_relay = ident_mod.load_or_create_identity(tmp / "id_d_relay", name_override="D")
        relay_trust = TrustStore(relay_dir)
        relay_trust.upsert_trusted(_trust_rec(id_b, "trusted"))
        relay_trust.upsert_trusted(_trust_rec(id_e_relay, "trusted"))
        relay_store = NodeStore(relay_dir)
        relay_table = NodeTable(id_a.node_id, relay_store, relay_trust)
        now_relay = wire_mod.now_ms()

        def _relay_stmt(ident, counter, name):
            return sign_statement(ident, caps_obj, ident.boot_id, "ready", counter, name=name,
                                  issued_at=now_relay, expires_at=now_relay + 300_000)

        def _relay_down():
            s_b = _relay_stmt(id_b, 1, "RelayB")
            s_c = _relay_stmt(id_c, 1, "RelayC")
            s_e = _relay_stmt(id_e_relay, 1, "RelayE")
            s_d = _relay_stmt(id_d_relay, 1, "RelayD")
            relay_table.merge_envelope({"statement": s_b, "hops": 0},
                                       direct_peer_id=id_b.node_id, now=now_relay)
            relay_table.merge_envelope({"statement": s_c, "hops": 1},
                                       direct_peer_id=id_b.node_id, now=now_relay)
            relay_table.merge_envelope({"statement": s_e, "hops": 0},
                                       direct_peer_id=id_e_relay.node_id, now=now_relay)
            relay_table.merge_envelope({"statement": s_d, "hops": 1},
                                       direct_peer_id=id_e_relay.node_id, now=now_relay)
            changed = relay_table.mark_relay_down(id_b.node_id)
            row_c = relay_store.get(id_c.node_id)
            row_d = relay_store.get(id_d_relay.node_id)
            ok1 = (changed == 1 and row_c["node_status"] == "unknown"
                   and row_c["link_status"] == "unknown"
                   and row_d["node_status"] == "ready")
            # record_link_down（bye/撤销路径）同样必须级联
            s_c2 = _relay_stmt(id_c, 2, "RelayC2")
            relay_table.merge_envelope({"statement": s_c2, "hops": 1},
                                       direct_peer_id=id_b.node_id, now=now_relay)
            before = relay_store.get(id_c.node_id)["node_status"]
            relay_table.record_link_down(id_b.node_id, now=now_relay)
            after = relay_store.get(id_c.node_id)
            row_b = relay_store.get(id_b.node_id)
            ok2 = (before == "ready" and row_b["link_status"] == "down"
                   and after["node_status"] == "unknown" and after["link_status"] == "unknown")
            return ok1 and ok2
        suite.run("RELAY-1", "中继邻居 down（record_link_down/bye）→ 经它看的 relayed 行 node_status=unknown",
                  _relay_down)

        def _relay_suspect_and_down_by_time():
            relay_table.record_peer_traffic(id_b.node_id, now=now_relay)
            s_c3 = _relay_stmt(id_c, 3, "RelayC3")
            relay_table.merge_envelope({"statement": s_c3, "hops": 1},
                                       direct_peer_id=id_b.node_id, now=now_relay)
            rows90 = relay_table.effective_rows(now=now_relay + 90_001)
            rb90 = [r for r in rows90 if r["node_id"] == id_b.node_id][0]
            rc90 = [r for r in rows90 if r["node_id"] == id_c.node_id][0]
            relay_table.record_peer_traffic(id_b.node_id, now=now_relay + 90_001)
            s_c4 = _relay_stmt(id_c, 4, "RelayC4")
            relay_table.merge_envelope({"statement": s_c4, "hops": 1},
                                       direct_peer_id=id_b.node_id, now=now_relay + 90_001)
            rows180 = relay_table.effective_rows(now=now_relay + 90_001 + 180_001)
            rb180 = [r for r in rows180 if r["node_id"] == id_b.node_id][0]
            rc180 = [r for r in rows180 if r["node_id"] == id_c.node_id][0]
            return (rb90["link_status"] == "suspect" and rc90["node_status"] == "unknown"
                    and rc90["link_status"] == "unknown"
                    and rb180["link_status"] == "down" and rc180["node_status"] == "unknown")
        suite.run("RELAY-2", "直连邻居 90s suspect / 180s down 的观测转态也会级联 relay 行 unknown",
                  _relay_suspect_and_down_by_time)

        # 不回发来源 + hops 边界（HiveService._outgoing_for_peer）
        gsvc_dir = tmp / "svc_gossip"; gsvc_dir.mkdir()
        gsvc = HiveService(root=ROOT, data_dir=str(gsvc_dir), name="GossipTest",
                           port=0, admin_port=0, discovery_port=0, log=lambda _m: None)
        gsvc.trust_store.upsert_trusted(_trust_rec(id_b, "trusted"))
        gsvc.trust_store.upsert_trusted(_trust_rec(id_d_relay, "trusted"))
        now_g = wire_mod.now_ms()

        def _g_stmt(ident, counter, name):
            return sign_statement(ident, caps_mod.build_caps(1), ident.boot_id, "ready",
                                  counter, name=name, issued_at=now_g,
                                  expires_at=now_g + 300_000)

        gsvc.table.merge_envelope({"statement": _g_stmt(id_b, 1, "G-B"), "hops": 0},
                                  direct_peer_id=id_b.node_id, now=now_g)
        gsvc.table.merge_envelope({"statement": _g_stmt(id_c, 1, "G-C"), "hops": 1},
                                  direct_peer_id=id_b.node_id, now=now_g)
        gsvc.table.merge_envelope({"statement": _g_stmt(id_d_relay, 1, "G-D"), "hops": 0},
                                  direct_peer_id=id_d_relay.node_id, now=now_g)

        def _no_echo_source():
            out = gsvc._outgoing_for_peer(id_b.node_id, {})
            origins = [(e.get("statement") or {}).get("origin_node_id") for e in out]
            return (id_c.node_id not in origins and id_b.node_id not in origins
                    and id_d_relay.node_id in origins)
        suite.run("GOSSIP-1", "_outgoing_for_peer 不向来源回发其告诉我的声明；其它节点仍转发",
                  _no_echo_source)

        def _hops_boundary():
            c2 = _g_stmt(id_c, 2, "G-C2")
            st2, _ = gsvc.table.merge_envelope({"statement": c2, "hops": 2},
                                               direct_peer_id=id_b.node_id, now=now_g)
            out_to_d = gsvc._outgoing_for_peer(id_d_relay.node_id, {})
            origins = [(e.get("statement") or {}).get("origin_node_id") for e in out_to_d]
            c3 = _g_stmt(id_c, 3, "G-C3")
            st3, _ = gsvc.table.merge_envelope({"statement": c3, "hops": 3},
                                               direct_peer_id=id_b.node_id, now=now_g)
            row_c = gsvc.node_store.get(id_c.node_id)
            ok = (st2 == "accepted" and id_c.node_id not in origins
                  and st3 == "hops_exceeded" and row_c["accepted_counter"] == 2)
            # 恢复 hops=1 供后续检查不影响断言
            c4 = _g_stmt(id_c, 4, "G-C4")
            gsvc.table.merge_envelope({"statement": c4, "hops": 1},
                                      direct_peer_id=id_b.node_id, now=now_g)
            return ok
        suite.run("GOSSIP-2", "hops=2 接收但不转发；hops>2 直接丢弃且不更新 counter",
                  _hops_boundary)

        def _service_caps_rev():
            rev_dir = tmp / "svc_rev2"; rev_dir.mkdir()
            srev = HiveService(root=ROOT, data_dir=str(rev_dir), name="Rev2",
                               port=0, admin_port=0, discovery_port=0,
                               log=lambda _m: None, caps_revision=2)
            own = srev.get_own_statement()
            who = srev.whoami_body()
            node_row = srev.get_nodes_view()[0]
            ok = (srev.caps["caps_revision"] == 2 and isinstance(own, dict)
                  and own.get("caps_revision") == 2 and who.get("caps_revision") == 2
                  and own.get("caps_digest") == caps_mod.build_caps(2)["caps_digest"]
                  and node_row.get("caps_revision") == 2)
            srev.stop_network()
            return ok
        suite.run("CAPS-3", "HiveService(caps_revision=2)：自身声明/whoami/节点表均体现 revision=2",
                  _service_caps_rev)

        def _caps_fetch_fail_observable():
            fail_dir = tmp / "svc_caps_fail"; fail_dir.mkdir()
            sfail = HiveService(root=ROOT, data_dir=str(fail_dir), name="CapsFail",
                                port=0, admin_port=0, discovery_port=0, log=lambda _m: None)
            rec = _trust_rec(id_b, "trusted")  # 无地址/端口：端点不可达
            sfail.trust_store.upsert_trusted(rec)
            target = {"revision": 5, "digest": "sha256:" + "a" * 64, "schema_version": 1}
            sfail._fetch_and_merge_caps(id_b.node_id, sfail.trust_store.get(id_b.node_id), target)
            audit_txt = (fail_dir / "audit.log").read_text(encoding="utf-8")
            st = sfail._caps_retry.get(id_b.node_id) or {}
            sfail.stop_network()
            return ('"event":"caps_fetch_failed"' in audit_txt
                    and '"revision":5' in audit_txt
                    and st.get("backoff") == 5.0
                    and float(st.get("next", 0.0)) > 0.0
                    and sfail.table.peer_caps(id_b.node_id) is None)
        suite.run("CAPM-4", "能力表取回失败：不崩、保留旧值、审计 caps_fetch_failed 并设置 2s 起始退避",
                  _caps_fetch_fail_observable)

        def _stop_network_sends_bye():
            bye_dir = tmp / "svc_bye"; bye_dir.mkdir()
            sbye = HiveService(root=ROOT, data_dir=str(bye_dir), name="ByeTest",
                               port=0, admin_port=0, discovery_port=0, log=lambda _m: None)
            rec_b = _trust_rec(id_b, "trusted")
            rec_b["peer_address"] = "127.0.0.1"; rec_b["peer_port"] = 12345
            rec_c = _trust_rec(id_c, "trusted")
            rec_c["peer_address"] = "127.0.0.1"; rec_c["peer_port"] = 12346
            sbye.trust_store.upsert_trusted(rec_b)
            sbye.trust_store.upsert_trusted(rec_c)
            calls = []
            orig_cls = server_mod.hive_client.HiveClient

            class FakeClient:
                def __init__(self, identity, rec, host, port, timeout=5.0, registry=None):
                    self.peer_id = rec.get("peer_node_id")
                    self.host = host
                    self.port = int(port)
                    self.timeout = timeout

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def bye(self, reason="shutdown"):
                    if self.peer_id == id_c.node_id:
                        raise RuntimeError("peer down")
                    calls.append((self.peer_id, self.host, self.port, reason, self.timeout))
                    return {"ok": True}

            server_mod.hive_client.HiveClient = FakeClient
            try:
                sbye.stop_network()
            finally:
                server_mod.hive_client.HiveClient = orig_cls
            return (len(calls) == 1 and calls[0][0] == id_b.node_id
                    and calls[0][1] == "127.0.0.1" and calls[0][2] == 12345
                    and calls[0][3] == "shutdown" and calls[0][4] <= 1.5)
        suite.run("BYE-1", "stop_network 对已信任邻居尽力发 bye：短超时、失败忽略并继续关停",
                  _stop_network_sends_bye)

        def _bye_guard_blocks_late_requests():
            bg_dir = tmp / "svc_bye_guard"; bg_dir.mkdir()
            now_box = [wire_mod.now_ms()]
            sguard = HiveService(root=ROOT, data_dir=str(bg_dir), name="ByeGuard",
                                 port=0, admin_port=0, discovery_port=0,
                                 log=lambda _m: None, now_fn=lambda: now_box[0])
            sguard.trust_store.upsert_trusted(_trust_rec(id_b, "trusted"))
            now0 = now_box[0]
            caps_one = caps_mod.build_caps(1)
            b_stmt = sign_statement(id_b, caps_one, id_b.boot_id, "ready", 1,
                                    name="GuardB", issued_at=now0, expires_at=now0 + 300_000)
            c_stmt = sign_statement(id_c, caps_one, id_c.boot_id, "ready", 1,
                                    name="GuardC", issued_at=now0, expires_at=now0 + 300_000)
            sguard.table.merge_envelope(
                {"statement": b_stmt, "relayed_by": id_b.node_id, "hops": 0,
                 "observed_at": now0, "source_node_id": id_b.node_id},
                direct_peer_id=id_b.node_id, now=now0)
            sguard.table.merge_envelope(
                {"statement": c_stmt, "relayed_by": id_b.node_id, "hops": 1,
                 "observed_at": now0, "source_node_id": id_b.node_id},
                direct_peer_id=id_b.node_id, now=now0)
            sguard.handle_bye(id_b.node_id, {"reason": "shutdown"})
            row_b0 = sguard.node_store.get(id_b.node_id) or {}
            c0 = [r for r in sguard.table.effective_rows(now=now0 + 100)
                  if r.get("node_id") == id_c.node_id][0]
            # 保护窗内：迟到 table/sync、带中继声明、whoami 触发的 record_peer_traffic 都不得翻 up
            sguard.handle_table_sync(id_b.node_id, {"since": {}, "statements": []})
            sguard.handle_table_sync(id_b.node_id, {"since": {}, "statements": [
                {"statement": c_stmt, "relayed_by": id_b.node_id, "hops": 1,
                 "observed_at": now0 + 150, "source_node_id": id_b.node_id}
            ]})
            sguard.record_peer_traffic(id_b.node_id, None)
            row_b1 = sguard.node_store.get(id_b.node_id) or {}
            c1 = [r for r in sguard.table.effective_rows(now=now0 + 200)
                  if r.get("node_id") == id_c.node_id][0]
            # 保护窗过期后，新的已认证流量可恢复为 up
            now_box[0] = now0 + 6_000
            sguard.handle_table_sync(id_b.node_id, {"since": {}, "statements": []})
            row_b2 = sguard.node_store.get(id_b.node_id) or {}
            sguard.stop_network()
            return (row_b0.get("link_status") == "down"
                    and row_b0.get("session_status") == "closed"
                    and c0.get("node_status") == "unknown"
                    and row_b1.get("link_status") == "down"
                    and row_b1.get("session_status") == "closed"
                    and row_b1.get("last_auth_ms") == row_b0.get("last_auth_ms")
                    and c1.get("node_status") == "unknown"
                    and c1.get("link_status") == "unknown"
                    and row_b2.get("link_status") == "up"
                    and row_b2.get("session_status") == "active")
        suite.run("BYE-2", "bye 保护窗内迟到已认证请求/中继声明不翻回 up；过期后流量可恢复 up",
                  _bye_guard_blocks_late_requests)

        def _relay_restores_after_bye_window():
            rr_dir = tmp / "svc_relay_restore"; rr_dir.mkdir()
            now_box = [wire_mod.now_ms()]
            srest = HiveService(root=ROOT, data_dir=str(rr_dir), name="RelayRestore",
                                port=0, admin_port=0, discovery_port=0,
                                log=lambda _m: None, now_fn=lambda: now_box[0])
            try:
                srest.trust_store.upsert_trusted(_trust_rec(id_b, "trusted"))
                now0 = now_box[0]
                caps_one = caps_mod.build_caps(1)
                b_stmt = sign_statement(id_b, caps_one, id_b.boot_id, "ready", 1,
                                        name="RR-B", issued_at=now0, expires_at=now0 + 300_000)
                c_stmt = sign_statement(id_c, caps_one, id_c.boot_id, "ready", 1,
                                        name="RR-C", issued_at=now0, expires_at=now0 + 300_000)
                srest.table.merge_envelope(
                    {"statement": b_stmt, "relayed_by": id_b.node_id, "hops": 0,
                     "observed_at": now0, "source_node_id": id_b.node_id},
                    direct_peer_id=id_b.node_id, now=now0)
                srest.table.merge_envelope(
                    {"statement": c_stmt, "relayed_by": id_b.node_id, "hops": 1,
                     "observed_at": now0, "source_node_id": id_b.node_id},
                    direct_peer_id=id_b.node_id, now=now0)
                c_before = srest.node_store.get(id_c.node_id) or {}
                ready_before = c_before.get("node_status") == "ready"
                acc_before = c_before.get("accepted_counter")
                stmt_counter_before = (c_before.get("statement") or {}).get("counter")
                # C 行 ready → record_link_down(B)（bye）→ C unknown
                srest.handle_bye(id_b.node_id, {"reason": "shutdown"})
                c_down = srest.node_store.get(id_c.node_id) or {}
                down_ok = (c_down.get("node_status") == "unknown"
                           and c_down.get("link_status") == "unknown")
                # 保护窗内一条已认证流量（空 table/sync）：不得重算，仍 unknown
                srest.handle_table_sync(id_b.node_id, {"since": {}, "statements": []})
                c_in = srest.node_store.get(id_c.node_id) or {}
                in_ok = (c_in.get("node_status") == "unknown"
                         and c_in.get("link_status") == "unknown")
                # 窗过期后一条已认证流量：按原声明重算恢复 ready（不是新声明）
                now_box[0] = now0 + 6_000
                srest.handle_table_sync(id_b.node_id, {"since": {}, "statements": []})
                c_after = srest.node_store.get(id_c.node_id) or {}
                b_after = srest.node_store.get(id_b.node_id) or {}
                after_ok = (c_after.get("node_status") == "ready"
                            and c_after.get("link_status") == "unknown"
                            and c_after.get("session_status") == "none"
                            and b_after.get("link_status") == "up"
                            and b_after.get("session_status") == "active")
                counters_ok = (acc_before == 1 and stmt_counter_before == 1
                               and c_after.get("accepted_counter") == acc_before
                               and (c_after.get("statement") or {}).get("counter") == stmt_counter_before)
                # 声明过 TTL 后即使邻居回流也不恢复：仍 unknown
                ttl_now = now0 + 301_000
                now_box[0] = ttl_now
                srest.table.record_link_down(id_b.node_id, now=ttl_now, reason="bye")
                now_box[0] = ttl_now + 6_000
                srest.handle_table_sync(id_b.node_id, {"since": {}, "statements": []})
                c_ttl = srest.node_store.get(id_c.node_id) or {}
                ttl_ok = (c_ttl.get("node_status") == "unknown"
                          and c_ttl.get("link_status") == "unknown")
                return ready_before and down_ok and in_ok and after_ok and counters_ok and ttl_ok
            finally:
                try:
                    srest.stop_network()
                except Exception:
                    pass
        suite.run("RELAY-3", "bye 窗内不重算；窗过期后已认证流量按 TTL 内原声明恢复 relayed 行，counter/statement 不变",
                  _relay_restores_after_bye_window)
        try:
            gsvc.stop_network()
        except Exception:
            pass

        # ============ seen 回滚保护（HiveService 单测） ============
        svc_dir = tmp / "svc"
        svc = HiveService(root=ROOT, data_dir=str(svc_dir), name="RBTest", port=0, admin_port=0,
                          discovery_port=0, log=lambda _m: None)
        def _rollback():
            before = svc.counter.current
            halted = svc.observe_seen(str(uuid.uuid4()), {svc.node_id: before + 1})
            after = svc.counter.current
            own = svc.get_own_statement()
            audit_txt = (svc_dir / "audit.log").read_text(encoding="utf-8")
            ok = (halted and svc.signing_halted and svc.node_status == "maintenance"
                  and own is None and svc.counter.current == after
                  and "counter_rollback" in audit_txt)
            return ok, f"before={before} after={after}"
        suite.run("RB-1", "seen[自己]>本机 counter：停签 + maintenance + 审计", _rollback)
        try:
            svc.stop_network()
        except Exception:
            pass

        # ============ 发现 ============
        fake_nid = "0a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
        ann_fields = {
            "node_id": fake_nid, "boot_id": "9b7e5d3c1a2f4e6d8c0b2a4f6e8d0c2b",
            "name": "B", "port": 8940, "pairing": True, "pair_port": 18943,
            "caps_schema_version": 1, "caps_revision": 1,
            "caps_digest": "sha256:" + "a" * 64, "ts": 1797400000000,
            "private_key": "SHOULD_NOT_APPEAR", "code": "123456", "token": "tok",
        }
        ann = make_announce(ann_fields)
        suite.run("DS-1", "hive-announce 字段齐全，且过滤私钥/配对码/token",
                  lambda: (ann["t"] == "hive-announce" and ann["v"] == 0 and ann["pairing"] is True
                           and ann["pair_port"] == 18943 and "private_key" not in ann
                           and "code" not in ann and "token" not in ann))
        suite.run("DS-2", "pairing=false 时广播不带 pair_port",
                  lambda: "pair_port" not in make_announce({**ann_fields, "pairing": False}))
        ann_bytes = json.dumps(ann, ensure_ascii=False).encode("utf-8")
        suite.run("DS-3", "解析 hive-announce 正常，忽略自身/mu-announce/畸形包",
                  lambda: (parse_announce(ann_bytes, "11111111-1111-4111-8111-111111111111") is not None
                           and parse_announce(ann_bytes, fake_nid) is None
                           and parse_announce(json.dumps({"t": "mu-announce", "id": "x"}).encode(), "self") is None
                           and parse_announce(b"not-json", "self") is None))
        def _disc_ttl():
            now_box = [1000]
            d = Discovery(fake_nid, lambda: ann_fields, 0, log=lambda _m: None,
                          now_fn=lambda: now_box[0], targets_fn=lambda: ["255.255.255.255"])
            pkt = json.dumps(make_announce({**ann_fields, "node_id": "6f1c2b8a-4e5d-4c1a-9b2e-7a3d5c8e9f01",
                                            "pairing": False}, now=1000), ensure_ascii=False).encode()
            d._ingest_packet(pkt, "127.0.0.1")
            got1 = d.get_discovered()
            now_box[0] = 16001
            got2 = d.get_discovered()
            return len(got1) == 1 and len(got2) == 0
        suite.run("DS-4", "发现候选 15 秒无广播后消失", _disc_ttl)
        def _bind_retry():
            logs = []
            d = Discovery(str(uuid.uuid4()), lambda: {"pairing": False}, 59999,
                          log=logs.append, targets_fn=lambda: ["255.255.255.255"])
            calls = [0]
            def boom():
                calls[0] += 1
                raise OSError("mock bind failure")
            d._open_socket = boom  # type: ignore[assignment]
            d.start()
            time.sleep(0.35)
            alive = d._thread is not None and d._thread.is_alive()
            d.stop()
            return alive and calls[0] >= 1 and any("绑定失败" in x for x in logs)
        suite.run("DS-5", "UDP 端口绑定失败不崩溃、记中文日志并重试", _bind_retry)
        suite.run("DS-6", "广播目标包含 255.255.255.255 且枚举不抛异常",
                  lambda: "255.255.255.255" in get_broadcast_targets())

        # ============ 配对纯逻辑与状态机 ============
        def _rate_limiter():
            t = [100.0]
            rl = pairing_mod.PairRateLimiter(clock=lambda: t[0], per_ip_limit=10,
                                             global_limit=100, wrong_limit=5, lock_seconds=60)
            for _ in range(5):
                rl.check_and_record("1.2.3.4"); rl.record_wrong("1.2.3.4")
            locked = _expect_raises(lambda: rl.check_and_record("1.2.3.4"), wire_mod.HiveError)
            t[0] += 60.1
            rl.check_and_record("1.2.3.4")
            return locked and rl.remaining_lock("1.2.3.4") == 0.0
        suite.run("PR-1", "错 5 次锁 60 秒；到期后恢复", _rate_limiter)
        def _rate_per_ip():
            t = [100.0]
            rl = pairing_mod.PairRateLimiter(clock=lambda: t[0], per_ip_limit=10, global_limit=100)
            for _ in range(10):
                rl.check_and_record("1.1.1.1")
            blocked = _expect_raises(lambda: rl.check_and_record("1.1.1.1"), wire_mod.HiveError)
            rl.check_and_record("2.2.2.2")
            return blocked
        suite.run("PR-2", "单 IP 每分钟 10 次尝试上限，其他 IP 不受影响", _rate_per_ip)
        ctx = pairing_mod.build_pair_context("hive/0.1", sas_ctx["pair_id"],
                                             id_a.node_id, id_b.node_id,
                                             id_a.key_fingerprint, id_b.key_fingerprint,
                                             "00" * 16, "ff" * 16)
        sig_ctx = pairing_mod.sign_pair_context(id_a, ctx)
        suite.run("PR-3", "pair ctx 签名/验签；换密钥或改 ctx 失败",
                  lambda: (pairing_mod.verify_pair_context_signature(id_a.public_key, ctx, sig_ctx)
                           and not pairing_mod.verify_pair_context_signature(id_b.public_key, ctx, sig_ctx)
                           and not pairing_mod.verify_pair_context_signature(id_a.public_key, {**ctx, "nonce_b": "01" * 16}, sig_ctx)))

        # PairingManager 状态机（真实临时 TLS 配对端口 + 直接调用管理器）
        class FakeService:
            def __init__(self, identity, data_dir):
                self.identity = identity
                self.trust_store = TrustStore(data_dir / "trustbase")
                self.audit = AuditLog(data_dir)
                self.port = 8940
                self.log = lambda _m: None
                self.changed = 0
                self.discovery = None  # type: ignore[assignment]
            @property
            def node_id(self):
                return self.identity.node_id
            def on_pairing_changed(self):
                self.changed += 1
            def on_trust_changed(self):
                self.changed += 1

        fake_dir = tmp / "pairing"; fake_dir.mkdir()
        fake_b = FakeService(id_b, fake_dir)
        pm = pairing_mod.PairingManager(fake_b, preferred_pair_port=0, log=lambda _m: None)
        def _pair_state_machine():
            opened = pm.open_window(ttl_s=5.0)
            code = opened["code"]; pair_port = opened["pair_port"]
            nonce_a = "00112233445566778899aabbccddeeff"
            body = {
                "code": code, "proto": "hive/0.1", "node_id": id_a.node_id, "name": "测试A",
                "identity_public_key": id_a.identity_public_key,
                "key_fingerprint": id_a.key_fingerprint, "key_version": 1,
                "identity_certificate": id_a.cert_pem, "nonce_a": nonce_a, "main_port": 8940,
            }
            begin = pm.pair_begin("127.0.0.1", body)
            pair_id = begin["pair_id"]
            b_peer = begin["peer"]
            pctx = pairing_mod.build_pair_context(
                "hive/0.1", pair_id, id_a.node_id, id_b.node_id,
                id_a.key_fingerprint, b_peer["key_fingerprint"], nonce_a, begin["nonce_b"])
            sas_value = pairing_mod.compute_sas(pctx)
            st_pending = pm.state()["pending"]
            # begin 后码一次性
            code_reuse = _expect_raises(lambda: pm.pair_begin("127.0.0.1", body), wire_mod.HiveError)
            sig_a = pairing_mod.sign_pair_context(id_a, pctx)
            # 只有 A 签名、B 未确认 -> 409 conflict，不写信任
            only_a_blocked = _expect_raises(lambda: pm.pair_accept("127.0.0.1", {"pair_id": pair_id, "sig_a": sig_a}), wire_mod.HiveError)
            no_trust_yet = fake_b.trust_store.get(id_a.node_id) is None
            conf = pm.confirm_pending(pair_id)
            accept = pm.pair_accept("127.0.0.1", {"pair_id": pair_id, "sig_a": sig_a})
            sig_b_ok = pairing_mod.verify_pair_context_signature(id_b.public_key, pctx, accept["sig_b"])
            trust_ok = (fake_b.trust_store.get(id_a.node_id) or {}).get("trust_status") == "trusted"
            replay = _expect_raises(lambda: pm.pair_accept("127.0.0.1", {"pair_id": pair_id, "sig_a": sig_a}), wire_mod.HiveError)
            pm.close_window()
            return (opened["code"] and len(opened["code"]) == 6 and pair_port > 0
                    and len(st_pending) == 1 and st_pending[0]["sas"] == sas_value
                    and code_reuse and only_a_blocked and no_trust_yet
                    and conf["state"] == "confirmed_peer" and accept["accepted"] is True and sig_b_ok
                    and trust_ok and replay)
        suite.run("PR-4", "配对状态机：码一次性/单方确认不写信任/双方确认后写信任/重放拒绝", _pair_state_machine)
        def _pair_window_expire():
            opened = pm.open_window(ttl_s=0.25)
            port = opened["pair_port"]
            time.sleep(0.4)
            was_open = pm.window_open()
            st = pm.state()
            closed = False
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=0.7)
                s.close()
            except OSError:
                closed = True
            pm.stop()
            return (not was_open) and (st["window_open"] is False) and closed
        suite.run("PR-5", "配对窗口过期自动关闭临时端口", _pair_window_expire)

        # PR-6：B 侧拒绝后清掉 pending、pair_id 失效、不写信任
        def _pair_deny():
            fake_dir2 = tmp / "pairing2"; fake_dir2.mkdir()
            fake2 = FakeService(id_b, fake_dir2)
            pm2 = pairing_mod.PairingManager(fake2, preferred_pair_port=0, log=lambda _m: None)
            ident_d = ident_mod.load_or_create_identity(tmp / "id_d", name_override="D")
            opened = pm2.open_window(ttl_s=5.0)
            nonce_a = "1234567890abcdef1234567890abcdef"
            body = {
                "code": opened["code"], "proto": "hive/0.1", "node_id": ident_d.node_id, "name": "D",
                "identity_public_key": ident_d.identity_public_key,
                "key_fingerprint": ident_d.key_fingerprint, "key_version": 1,
                "identity_certificate": ident_d.cert_pem, "nonce_a": nonce_a, "main_port": 8940,
            }
            begin = pm2.pair_begin("127.0.0.1", body)
            pctx = pairing_mod.build_pair_context(
                "hive/0.1", begin["pair_id"], ident_d.node_id, id_b.node_id,
                ident_d.key_fingerprint, id_b.key_fingerprint, nonce_a, begin["nonce_b"])
            sig_a = pairing_mod.sign_pair_context(ident_d, pctx)
            denied = pm2.deny(begin["pair_id"])
            accept_rejected = _expect_raises(
                lambda: pm2.pair_accept("127.0.0.1", {"pair_id": begin["pair_id"], "sig_a": sig_a}),
                wire_mod.HiveError)
            ok = (denied.get("denied") is True and accept_rejected
                  and fake2.trust_store.get(ident_d.node_id) is None
                  and pm2.state()["pending"] == [])
            pm2.close_window()
            return ok
        suite.run("PR-6", "拒绝/取消后 pending 清除、pair_id 失效、不写信任", _pair_deny)

        # PR-7：--pair-port 固定时窗口使用指定端口
        def _pair_fixed_port():
            s = socket.socket(); s.bind(("127.0.0.1", 0)); pref = s.getsockname()[1]; s.close()
            fake_dir3 = tmp / "pairing3"; fake_dir3.mkdir()
            fake3 = FakeService(id_b, fake_dir3)
            pm3 = pairing_mod.PairingManager(fake3, preferred_pair_port=pref, log=lambda _m: None)
            opened = pm3.open_window(ttl_s=1.0)
            ok = opened["pair_port"] == pref
            pm3.close_window()
            pm3.stop()
            return ok
        suite.run("PR-7", "preferred_pair_port/--pair-port 生效", _pair_fixed_port)

        # ============ 存储 / 数据目录回退 ============
        def _fallback():
            root2 = tmp / "fallback_root"; (root2 / "data").mkdir(parents=True)
            # 让 data/hive 无法创建：data/hive 先放一个同名文件
            (root2 / "data" / "hive").write_text("blocked", encoding="utf-8")
            logs = []
            got = resolve_data_dir(root2, None, logs.append)
            return got == root2 / "hive_data" and got.is_dir() and any("回退到 hive_data" in m for m in logs)
        suite.run("FB-1", "data/hive 不可写时回退 hive_data/ 并中文提示", _fallback)
        def _service_fallback():
            root3 = tmp / "fallback_service_root"
            (root3 / "data").mkdir(parents=True)
            (root3 / "data" / "hive").write_text("blocked", encoding="utf-8")
            logs = []
            svc2 = HiveService(root=root3, data_dir=None, name="FbSvc", port=0, admin_port=0,
                               discovery_port=0, log=logs.append)
            ok = (svc2.data_dir == root3 / "hive_data" and svc2.data_dir.is_dir()
                  and any("回退到 hive_data" in m for m in logs))
            svc2.stop_network()
            return ok
        suite.run("FB-3", "HiveService 默认数据目录不可写时实际回退并提示", _service_fallback)
        def _explicit_dir():
            r = tmp / "explicit_root"; r.mkdir()
            got = resolve_data_dir(r, str(tmp / "custom_data"))
            return got == tmp / "custom_data" and got.is_dir()
        suite.run("FB-2", "显式 --data-dir 按指定路径使用", _explicit_dir)
        def _trust_store():
            d = tmp / "trust_store"; d.mkdir()
            ts = TrustStore(d)
            ts.upsert_trusted(_trust_rec(id_b, "trusted"))
            ts.mark_revoked(id_b.node_id, reason="test")
            ts2 = TrustStore(d)
            rec = ts2.get(id_b.node_id)
            return rec is not None and rec["trust_status"] == "revoked" and rec["revoked_at"] is not None and ts2.trusted_cert_pems() == []
        suite.run("STORE-1", "信任记录原子落盘、撤销保留记录、revoked 不进 TLS 信任表", _trust_store)
        def _atomic_no_tmp():
            d = tmp / "atomic"; d.mkdir()
            p = d / "x.json"
            atomic_write_json(p, {"a": 1})
            leftovers = [x.name for x in d.iterdir() if x.name != "x.json"]
            return json.loads(p.read_text(encoding="utf-8"))["a"] == 1 and not leftovers
        suite.run("STORE-2", "原子写盘不残留临时文件", _atomic_no_tmp)

        # ============ TLS 配置 ============
        suite.run("TLS-1", "运行时支持 TLS 1.3", lambda: bool(getattr(ssl, "HAS_TLSv1_3", False) and hasattr(ssl.TLSVersion, "TLSv1_3")))
        def _tls_contexts():
            srv_ctx = svc.get_server_ssl_context()
            pair_ctx = pm._build_pair_server_context() if False else ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            # 直接用 pairing 管理器构建配对服务端上下文
            pm2 = pairing_mod.PairingManager(fake_b, log=lambda _m: None)
            pctx = pm2._build_pair_server_context()
            cctx = client_mod.make_pair_client_context()
            return (srv_ctx.minimum_version == ssl.TLSVersion.TLSv1_3
                    and srv_ctx.maximum_version == ssl.TLSVersion.TLSv1_3
                    and srv_ctx.verify_mode == ssl.CERT_REQUIRED
                    and pctx.minimum_version == ssl.TLSVersion.TLSv1_3
                    and pctx.maximum_version == ssl.TLSVersion.TLSv1_3
                    and pctx.verify_mode == ssl.CERT_NONE
                    and cctx.minimum_version == ssl.TLSVersion.TLSv1_3
                    and cctx.maximum_version == ssl.TLSVersion.TLSv1_3
                    and cctx.verify_mode == ssl.CERT_NONE)
        suite.run("TLS-2", "主端口服务端 TLS1.3+CERT_REQUIRED；配对服务端 TLS1.3+CERT_NONE；配对客户端单向", _tls_contexts)

        # ============ 管理指纹与端点形状（无网络） ============
        def _admin_state_shape():
            st = svc.get_admin_state()
            return (set(["self", "discovered", "trust", "nodes", "pairing"]).issubset(st.keys())
                    and st["self"]["key_fingerprint_display"] == ident_mod.display_fingerprint(st["self"]["key_fingerprint"])
                    and set(["window_open", "code", "pair_port", "expires_at", "pending", "outgoing"]).issubset(st["pairing"].keys()))
        suite.run("ADM-1", "/api/state 结构含 self/discovered/trust/nodes/pairing 与指纹显示", _admin_state_shape)

        # ============ v1 ops 客户端 / 能力详情 / 管理路由 ============
        def _ops_parse_ok():
            env = _ops_envelope({"ok": True, "op": "events.list",
                                 "result": {"items": [{"id": "e1"}], "count": 1}})
            got = ops_mod.parse_ops_json(200, env)
            bare = json.dumps({"ok": True, "op": "events.list",
                               "result": {"items": [], "count": 0}}).encode("utf-8")
            got2 = ops_mod.parse_ops_json(200, bare)
            return (got == {"items": [{"id": "e1"}], "count": 1}
                    and got2 == {"items": [], "count": 0})
        suite.run("OPS-1", "parse_ops_json(200)：轻信封/裸 body 成功取 result", _ops_parse_ok)

        def _ops_parse_errors():
            pairs = [(400, "bad_request"), (403, "forbidden"), (404, "not_found"),
                     (429, "rate_limited"), (500, "internal")]
            for status, code in pairs:
                try:
                    ops_mod.parse_ops_json(status, _ops_error_envelope(code, "msg-" + code))
                    return False, f"status={status} 未抛异常"
                except ops_mod.OpsError as exc:
                    if exc.code != code or exc.status != status:
                        return False, f"status={status} got code={exc.code} status={exc.status}"
            return True
        suite.run("OPS-2", "parse_ops_json：400/403/404/429/500 错误信封映射 code/status", _ops_parse_errors)

        def _ops_parse_bad_json():
            for raw in (b"<html>oops</html>", b"{bad json", b""):
                try:
                    ops_mod.parse_ops_json(200, raw)
                    return False, f"raw={raw!r} 未抛异常"
                except ops_mod.OpsError as exc:
                    if exc.code != "internal" or "看不懂" not in exc.message:
                        return False, f"raw={raw!r} got {exc.code}/{exc.message}"
            return True
        suite.run("OPS-3", "parse_ops_json：非 JSON/坏 JSON → internal 对方回复看不懂", _ops_parse_bad_json)

        def _ops_parse_no_envelope():
            want = {400: "bad_request", 403: "forbidden", 404: "not_found",
                    429: "rate_limited", 500: "internal"}
            for status, code in want.items():
                for raw in (b"{}", b'"plain"'):
                    try:
                        ops_mod.parse_ops_json(status, raw)
                        return False, f"status={status} raw={raw!r} 未抛异常"
                    except ops_mod.OpsError as exc:
                        if exc.code != code or exc.status != status or not exc.message:
                            return False, f"status={status} raw={raw!r} got {exc.code}/{exc.status}/{exc.message!r}"
            return True
        suite.run("OPS-4", "parse_ops_json：无信封错误状态按状态映射 code/status + 中文 message", _ops_parse_no_envelope)

        def _ops_caps_verify():
            c = caps_mod.build_caps(2)
            decl = {"revision": 2, "digest": c["caps_digest"], "schema_version": 1}
            okv = ops_mod.verify_caps_against_declaration(c, decl)
            if not (okv["verified"] is True and okv["checks"]["self_digest_ok"] is True
                    and okv["checks"]["matches_declaration"] is True
                    and okv["checks"]["reasons"] == []
                    and okv["caps_digest"] == c["caps_digest"]):
                return False, f"okv={okv}"
            bad_decl = {"revision": 3, "digest": "sha256:" + "0" * 64, "schema_version": 9}
            badv = ops_mod.verify_caps_against_declaration(c, bad_decl)
            if not (badv["verified"] is False and badv["checks"]["self_digest_ok"] is True
                    and badv["checks"]["matches_declaration"] is False
                    and len(badv["checks"]["reasons"]) >= 3):
                return False, f"badv={badv}"
            tampered = copy.deepcopy(c)
            tampered["limits"]["max_table_hops"] = 9
            tampv = ops_mod.verify_caps_against_declaration(tampered, decl)
            if not (tampv["verified"] is False and tampv["checks"]["self_digest_ok"] is False):
                return False, f"tampv={tampv}"
            return True
        suite.run("CAPS-OPS-1", "caps 核对：自洽通过 / 与声明一致 / 不一致列 reasons / 篡改摘要不通过", _ops_caps_verify)

        def _ops_caps_no_decl():
            c = caps_mod.build_caps(1)
            v = ops_mod.verify_caps_against_declaration(c, None)
            tampered = copy.deepcopy(c)
            tampered["limits"]["max_table_hops"] = 7
            v2 = ops_mod.verify_caps_against_declaration(tampered, None)
            return (v["verified"] is None and v["checks"]["matches_declaration"] is None
                    and v["checks"]["self_digest_ok"] is True
                    and v2["verified"] is None and v2["checks"]["self_digest_ok"] is False)
        suite.run("CAPS-OPS-2", "caps 无已接受声明 → verified=null（不算不一致）", _ops_caps_no_decl)

        def _ops_client_call():
            srv = _FakeOpsServer(["peer-1"])
            good = {"ok": True, "op": "events.list",
                    "result": {"items": [{"id": "e1"}, {"id": "e2"}], "count": 2}}
            fake = _FakeHiveClient(response=(200, "application/json", _ops_envelope(good)))
            orig = ops_mod._open_client
            ops_mod._open_client = lambda server, pid, timeout=5.0: fake
            try:
                res = ops_mod.ops_call(srv, "peer-1", "events.list", {"limit": 20})
                ev, a = srv.audit.rows[-1]
                return (res == good["result"] and fake.calls
                        and fake.calls[0]["path"] == "/hive/v0/ops"
                        and fake.calls[0]["body"] == {"op": "events.list", "args": {"limit": 20}}
                        and ev == "ops_call"
                        and a == {"peer_node_id": "peer-1", "op": "events.list",
                                  "ok": True, "error": "", "count": 2})
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-5", "ops_call 200 轻信封返回 result 且成功写审计 ops_call", _ops_client_call)

        def _ops_client_errors():
            srv = _FakeOpsServer(["peer-1"])
            orig = ops_mod._open_client
            try:
                fake403 = _FakeHiveClient(response=(403, "application/json",
                                                    _ops_error_envelope("forbidden", "缺少授权：events.list")))
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake403
                try:
                    ops_mod.ops_call(srv, "peer-1", "events.list", {"limit": 20})
                    return False, "403 未抛异常"
                except ops_mod.OpsError as exc:
                    ev, a = srv.audit.rows[-1]
                    if not (exc.code == "forbidden" and exc.status == 403 and ev == "ops_call"
                            and a.get("ok") is False and a.get("error") == "forbidden" and a.get("count") == 0):
                        return False, f"403 结果不符 exc={exc.code}/{exc.status} audit={a}"

                fake_bad = _FakeHiveClient(response=(200, "application/json", b"not-json"))
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake_bad
                try:
                    ops_mod.ops_call(srv, "peer-1", "events.list", {"limit": 20})
                    return False, "坏 JSON 未抛异常"
                except ops_mod.OpsError as exc:
                    ev, a = srv.audit.rows[-1]
                    if not (exc.code == "internal" and a.get("ok") is False and a.get("error") == "internal"):
                        return False, f"坏 JSON 结果不符 {exc.code} {a}"

                fake_to = _FakeHiveClient(error=TimeoutError("timeout"))
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake_to
                try:
                    ops_mod.ops_call(srv, "peer-1", "events.list", {"limit": 20})
                    return False, "超时未抛异常"
                except ops_mod.OpsError as exc:
                    ev, a = srv.audit.rows[-1]
                    if not (exc.code == "unreachable" and a.get("ok") is False
                            and a.get("error") == "unreachable" and a.get("count") == 0):
                        return False, f"超时结果不符 {exc.code} {a}"
                return True
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-6", "ops_call：403/坏 JSON/超时映射 OpsError 且失败也写审计（异常=unreachable）", _ops_client_errors)

        def _ops_client_thumb():
            srv = _FakeOpsServer(["peer-1"])
            orig = ops_mod._open_client
            try:
                jpeg = b"\xff\xd8\xff\xe0fake-jpeg"
                fake = _FakeHiveClient(response=(200, "image/jpeg; charset=binary", jpeg))
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake
                data = ops_mod.ops_thumb(srv, "peer-1", "ev-1")
                ev, a = srv.audit.rows[-1]
                if not (data == jpeg and ev == "ops_call" and a.get("op") == "events.thumb"
                        and a.get("ok") is True and a.get("count") == 0):
                    return False, f"thumb ok 结果不符 data={len(data)} audit={a}"
                fake_err = _FakeHiveClient(response=(403, "application/json",
                                                     _ops_error_envelope("forbidden", "缺少授权：events.thumb")))
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake_err
                try:
                    ops_mod.ops_thumb(srv, "peer-1", "ev-1")
                    return False, "thumb 403 未抛异常"
                except ops_mod.OpsError as exc:
                    ev, a = srv.audit.rows[-1]
                    if not (exc.code == "forbidden" and a.get("ok") is False and a.get("error") == "forbidden"):
                        return False, f"thumb 403 结果不符 {exc.code} {a}"
                return True
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-7", "ops_thumb：200 image/jpeg 返回 bytes / 403 映射 OpsError / 都写审计", _ops_client_thumb)

        def _ops_peer_caps_detail():
            c = caps_mod.build_caps(3)
            decl = {"revision": 3, "digest": c["caps_digest"], "schema_version": 1}
            srv = _FakeOpsServer(["peer-1"])
            srv.table = type("_T", (), {"caps_declared": lambda self, pid: decl})()
            srv.trust_store._records["peer-1"]["peer_name"] = "手机X"
            srv.trust_store._records["peer-1"]["key_fingerprint"] = "sha256:" + "ab" * 32
            srv.get_nodes_view = lambda: [{
                "node_id": "peer-1", "name": "手机X", "trust_status": "trusted",
                "statement": {"node_status": "ready", "key_fingerprint": "sha256:" + "ab" * 32},
                "link_status": "up", "session_status": "active",
                "caps_revision": 3, "source": {"kind": "direct", "hops": 0},
                "addrs": ["192.0.2.1:8940"],
            }]
            fake = _FakeHiveClient(whoami={"node_id": "peer-1"}, caps=c)
            orig = ops_mod._open_client
            ops_mod._open_client = lambda server, pid, timeout=5.0: fake
            try:
                r = ops_mod.peer_caps_detail(srv, "peer-1")
                if not (r["ok"] is True and r["verified"] is True and r["node"]["name"] == "手机X"
                        and r["node"]["node_status"] == "ready" and r["node"]["link_status"] == "up"
                        and r["node"]["caps_revision"] == 3
                        and r["node"]["source"]["kind"] == "direct"
                        and r["node"]["key_fingerprint_display"]):
                    return False, f"detail={r}"

                fake_bad = _FakeHiveClient(whoami={"node_id": "someone-else"}, caps=c)
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake_bad
                try:
                    ops_mod.peer_caps_detail(srv, "peer-1")
                    return False, "whoami 串线未拒绝"
                except ops_mod.OpsError as exc:
                    if exc.code != "forbidden":
                        return False, f"串线期望 forbidden 得 {exc.code}"

                srv.table = type("_T0", (), {"caps_declared": lambda self, pid: None})()
                fake2 = _FakeHiveClient(whoami={"node_id": "peer-1"}, caps=c)
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake2
                r2 = ops_mod.peer_caps_detail(srv, "peer-1")
                if r2["verified"] is not None:
                    return False, f"无声明 verified 应为 None 得 {r2['verified']}"
                return True
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-8", "peer_caps_detail：whoami 核对 / 声明核对 / 无声明 null / 节点字段", _ops_peer_caps_detail)

        def _client_raw_headers_passthrough():
            class _FakeSock:
                def gettimeout(self):
                    return 5.0
                def settimeout(self, t):
                    pass
            class _FakeConn:
                def __init__(self, resp):
                    self.resp = resp
                    self.closed = False
                    self.sock = _FakeSock()
                    self.seen = None
                def request_bytes(self, method, path, body=None, headers=None, close=False):
                    self.seen = (method, path, body, headers, close)
                    return self.resp
                def close(self):
                    self.closed = True

            cli = object.__new__(client_mod.HiveClient)
            cli.registry = None
            cli.conn = _FakeConn((200, {"Content-Type": "video/mp4", "X-File-Size": "100",
                                        "X-Offset": "4", "X-Length": "3"}, b"abc"))
            st, hdrs, raw = cli.request_raw_headers(
                "POST", "/hive/v0/ops", body={"op": "events.file", "args": {}},
                headers={"Accept": "*/*"},
            )
            want_h = {"content-type": "video/mp4", "x-file-size": "100",
                      "x-offset": "4", "x-length": "3"}
            if not (st == 200 and raw == b"abc" and hdrs == want_h):
                return False, f"headers={hdrs} raw={raw!r}"
            if not (cli.conn.seen[0] == "POST" and cli.conn.seen[1] == "/hive/v0/ops"
                    and cli.conn.seen[2] == b'{"op":"events.file","args":{}}'
                    and cli.conn.seen[3] == {"Accept": "*/*"} and cli.conn.seen[4] is False):
                return False, f"seen={cli.conn.seen}"
            cli.conn = _FakeConn((200, {"Content-Type": "video/mp4; charset=binary"}, b"xyz"))
            st2, ct2, raw2 = cli.request_raw("POST", "/hive/v0/ops", body=b"raw")
            if not (st2 == 200 and ct2 == "video/mp4; charset=binary" and raw2 == b"xyz"):
                return False, f"request_raw={st2}/{ct2}/{raw2!r}"
            return True
        suite.run("OPS-9", "request_raw_headers 透传小写 headers/正文；旧 request_raw 仍返回 3 元组", _client_raw_headers_passthrough)

        def _ops_file_chunk_ok():
            srv = _FakeOpsServer(["peer-1"])
            headers = {"content-type": "Video/MP4; charset=binary",
                       "x-file-size": "1024", "x-offset": "0", "x-length": "4"}
            fake = _FakeHiveClient(response=(200, headers, b"abcd"))
            orig = ops_mod._open_client
            ops_mod._open_client = lambda server, pid, timeout=5.0: fake
            try:
                chunk = ops_mod.ops_file_chunk(srv, "peer-1", "ev-1", 0, 4)
                if not (chunk["data"] == b"abcd" and chunk["size"] == 1024
                        and chunk["offset"] == 0 and chunk["length"] == 4
                        and chunk["content_type"] == "video/mp4"):
                    return False, f"chunk={chunk}"
                if (fake.calls[0]["path"] != "/hive/v0/ops"
                        or fake.calls[0]["body"] != {
                            "op": "events.file",
                            "args": {"id": "ev-1", "offset": 0, "length": 4}}):
                    return False, f"call={fake.calls[0]}"
                if srv.audit.rows:
                    return False, f"unexpected audit {srv.audit.rows}"
                return True
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-10", "ops_file_chunk 200 解析头/正文并归一 content-type，且本函数不写审计", _ops_file_chunk_ok)

        def _ops_file_chunk_bad_headers():
            srv = _FakeOpsServer(["peer-1"])
            base = {"content-type": "video/mp4", "x-file-size": "1024",
                    "x-offset": "8", "x-length": "4"}
            def mk(**kw):
                h = dict(base)
                h.update(kw)
                return h
            cases = [
                ("bad-ct", mk(**{"content-type": "image/jpeg"}), b"abcd"),
                ("no-ct", {k: v for k, v in base.items() if k != "content-type"}, b"abcd"),
                ("no-size", {k: v for k, v in base.items() if k != "x-file-size"}, b"abcd"),
                ("no-offset", {k: v for k, v in base.items() if k != "x-offset"}, b"abcd"),
                ("no-length", {k: v for k, v in base.items() if k != "x-length"}, b"abcd"),
                ("offset-mismatch", mk(**{"x-offset": "7"}), b"abcd"),
                ("length-mismatch", mk(**{"x-length": "3"}), b"abcd"),
                ("length-zero", mk(**{"x-length": "0"}), b""),
                ("size-zero", mk(**{"x-file-size": "0"}), b"abcd"),
                ("size-too-big", mk(**{"x-file-size": str(209715201)}), b"abcd"),
                ("size-not-int", mk(**{"x-file-size": "12x"}), b"abcd"),
                ("size-plus", mk(**{"x-file-size": "+12"}), b"abcd"),
                ("offset-too-big", mk(**{"x-offset": str(209715201)}), b"abcd"),
            ]
            orig = ops_mod._open_client
            try:
                for name, hdrs, data in cases:
                    fake = _FakeHiveClient(response=(200, hdrs, data))
                    ops_mod._open_client = lambda server, pid, timeout=5.0, _f=fake: _f
                    try:
                        ops_mod.ops_file_chunk(srv, "peer-1", "ev-1", 8, 4)
                        return False, f"{name} did not raise"
                    except ops_mod.OpsError as exc:
                        if not (exc.code == "internal" and exc.message == "对方回复缺响应头/看不懂"):
                            return False, f"{name} -> {exc.code}/{exc.message}"
                return True
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-11", "ops_file_chunk 坏 content-type / 缺 X-* / X-Offset 不符 / X-Length 不符 / X-File-Size 越界 → internal", _ops_file_chunk_bad_headers)

        def _ops_file_chunk_errors():
            srv = _FakeOpsServer(["peer-1"])
            orig = ops_mod._open_client
            try:
                cases = [
                    (403, "forbidden", "缺少授权：events.file"),
                    (404, "not_found", "无对应事件文件"),
                    (429, "rate_limited", "请求太频繁"),
                    (400, "bad_request", "文件超过 200 MB 上限"),
                ]
                for st, code_in, msg_in in cases:
                    fake = _FakeHiveClient(response=(
                        st, {"content-type": "application/json"},
                        _ops_error_envelope(code_in, msg_in)))
                    ops_mod._open_client = lambda server, pid, timeout=5.0, _f=fake: _f
                    try:
                        ops_mod.ops_file_chunk(srv, "peer-1", "ev-1", 0, 4)
                        return False, f"{code_in} did not raise"
                    except ops_mod.OpsError as exc:
                        if not (exc.code == code_in and exc.message == msg_in and exc.status == st):
                            return False, f"{code_in} -> {exc.code}/{exc.message}/{exc.status}"
                fake = _FakeHiveClient(response=(400, {}, b"{}"))
                ops_mod._open_client = lambda server, pid, timeout=5.0: fake
                try:
                    ops_mod.ops_file_chunk(srv, "peer-1", "ev-1", 0, 4)
                    return False, "bare 400 did not raise"
                except ops_mod.OpsError as exc:
                    if exc.code != "bad_request" or exc.status != 400:
                        return False, f"bare 400 -> {exc.code}/{exc.status}"
                if srv.audit.rows:
                    return False, f"unexpected audit {srv.audit.rows}"
                return True
            finally:
                ops_mod._open_client = orig
        suite.run("OPS-12", "ops_file_chunk 非 200（403/404/429/400 与裸状态）映射 OpsError 并保留 MU 中文，不写审计", _ops_file_chunk_errors)

        def _mk_chunk(data, offset, size, ctype="video/mp4"):
            return {"data": data, "size": size, "offset": offset,
                    "length": len(data), "content_type": ctype}

        def _pump_three_chunks():
            part1 = b"A" * (1024 * 1024 * 4)
            part2 = b"B" * (1024 * 1024 * 4)
            part3 = b"C" * 100
            size = len(part1) + len(part2) + len(part3)
            first = _mk_chunk(part1, 0, size)
            out = []
            headers_seen = []
            reqs = []
            parts = {len(part1): part2, len(part1) + len(part2): part3}
            def fetch(off, length):
                reqs.append((off, length))
                return _mk_chunk(parts[off], off, size)
            ok, err, written = _pump_download(
                fetch, lambda ch: headers_seen.append(ch["size"]), out.append, first)
            full = b"".join(out)
            if not (ok and err == "" and written == size and full == part1 + part2 + part3):
                return False, f"ok={ok} err={err} written={written} size={size}"
            if headers_seen != [size] or reqs != [
                    (len(part1), len(part2)), (len(part1) + len(part2), len(part3))]:
                return False, f"headers={headers_seen} reqs={reqs}"
            return True
        suite.run("DL-1", "_pump_download：3 块拼装完整数据、响应头只写 1 次、每块 offset/length 请求正确", _pump_three_chunks)

        def _pump_mid_ops_error():
            size = 10
            first = _mk_chunk(b"abcd", 0, size)
            out = []
            def fetch(off, length):
                raise ops_mod.OpsError("rate_limited", "请求太频繁", 429)
            ok, err, written = _pump_download(fetch, lambda ch: None, out.append, first)
            return (ok is False and err == "rate_limited" and written == 4
                    and b"".join(out) == b"abcd"), f"{ok}/{err}/{written}"
        suite.run("DL-2", "_pump_download：中途 OpsError 立即中止并返回已写字节", _pump_mid_ops_error)

        def _pump_zero_chunk():
            size = 10
            first = _mk_chunk(b"abcd", 0, size)
            out = []
            def fetch(off, length):
                return _mk_chunk(b"", off, size)
            ok, err, written = _pump_download(fetch, lambda ch: None, out.append, first)
            return (ok is False and err == "internal" and written == 4
                    and b"".join(out) == b"abcd"), f"{ok}/{err}/{written}"
        suite.run("DL-3", "_pump_download：后续 0 长度块立即中止", _pump_zero_chunk)

        def _pump_mismatch():
            size = 10
            first = _mk_chunk(b"abcd", 0, size)
            bads = [
                _mk_chunk(b"efgh", 5, size),
                _mk_chunk(b"efgh", 4, size + 1),
                _mk_chunk(b"efgh", 4, size, "audio/mp4"),
            ]
            for bad in bads:
                out = []
                ok, err, written = _pump_download(
                    lambda off, ln, _b=bad: _b, lambda ch: None, out.append, first)
                if not (ok is False and err == "internal" and written == 4
                        and b"".join(out) == b"abcd"):
                    return False, f"bad={bad} -> {ok}/{err}/{written}"
            first9 = _mk_chunk(b"abcd", 0, 9)
            out = []
            bad2 = _mk_chunk(b"efghij", 4, 9)
            ok, err, written = _pump_download(
                lambda off, ln: bad2, lambda ch: None, out.append, first9)
            return (ok is False and err == "internal" and written == 4), f"overshoot -> {ok}/{err}/{written}"
        suite.run("DL-4", "_pump_download：X-Offset / X-File-Size / content-type 不符或越过总大小 → 中止", _pump_mismatch)

        def _pump_block_cap():
            size = 10
            first = _mk_chunk(b"A", 0, size)
            fetch_calls = []
            def fetch(off, length):
                fetch_calls.append((off, length))
                return _mk_chunk(b"B", off, size)
            out = []
            ok, err, written = _pump_download(fetch, lambda ch: None, out.append, first)
            return (ok is False and err == "internal" and written == 2
                    and len(fetch_calls) == 1
                    and b"".join(out) == b"AB"), f"{ok}/{err}/{written}/{len(fetch_calls)}"
        suite.run("DL-5", "_pump_download：块数上限 ceil(size/4MiB)+1 生效（1 字节块也会被截停）", _pump_block_cap)

        def _pump_client_closed():
            size = 10
            first = _mk_chunk(b"abcd", 0, size)
            def boom(d):
                raise BrokenPipeError("gone")
            ok, err, written = _pump_download(
                lambda off, ln: _mk_chunk(b"ef", off, size), lambda ch: None, boom, first)
            if not (ok is False and err == "client_closed" and written == 0):
                return False, f"first write {ok}/{err}/{written}"
            calls = {"n": 0}
            def wb2(d):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise ConnectionResetError("gone")
            ok2, err2, written2 = _pump_download(
                lambda off, ln: _mk_chunk(b"efghij", off, size),
                lambda ch: None, wb2, first)
            return (ok2 is False and err2 == "client_closed" and written2 == 4), \
                f"second write {ok2}/{err2}/{written2}"
        suite.run("DL-6", "_pump_download：写头/写正文遇 BrokenPipe/ConnectionReset → client_closed 并带已写字节", _pump_client_closed)

        def _pump_bad_first():
            called = []
            bad = {"data": b"abcd", "size": 10, "offset": 1, "length": 4, "content_type": "video/mp4"}
            ok, err, written = _pump_download(
                lambda off, ln: None, lambda ch: called.append("h"), lambda d: called.append("w"), bad)
            if ok or err != "internal" or written != 0 or called:
                return False, f"offset {ok}/{err}/{written}/{called}"
            bad_ct = {"data": b"abcd", "size": 10, "offset": 0, "length": 4,
                      "content_type": "image/jpeg"}
            ok2, err2, w2 = _pump_download(
                lambda off, ln: None, lambda ch: called.append("h"), lambda d: called.append("w"), bad_ct)
            return (ok2 is False and err2 == "internal" and w2 == 0 and not called), \
                f"ct {ok2}/{err2}/{w2}/{called}"
        suite.run("DL-7", "_pump_download：首块非法（offset/类型）不写响应头、不写字节", _pump_bad_first)

        def _admin_page_ops_markup():
            need = ['id="ops-events"', 'id="ops-peer"', 'id="ops-banner"', 'id="ops-table"',
                    'id="cap-modal"', 'id="cap-modal-close"', '能力详情', '手机事件（v1）',
                    'onerror', '无缩略图 / 无权限', 'data-node-id']
            missing = [x for x in need if x not in ADMIN_PAGE]
            return not missing, f"missing={missing}"
        suite.run("ADM-OPS-0", "管理页含能力详情弹层/手机事件区块/缩略图 onerror 占位", _admin_page_ops_markup)

        ops_svc_dir = tmp / "ops_admin_svc"
        ops_svc = HiveService(root=ROOT, data_dir=str(ops_svc_dir), name="OpsAdminTest",
                              port=0, admin_port=0, discovery_port=0, log=lambda _m: None)
        admin_srv, admin_th, admin_port = start_admin_server(ops_svc, 0)
        try:
            untrusted = "00000000-0000-4000-8000-000000000000"

            def _ops_audit_rows():
                p = ops_svc.audit.path
                if not p.exists():
                    return []
                rows = []
                for line in p.read_text(encoding="utf-8").splitlines():
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("event") == "ops_call" and obj.get("op") == "events.file":
                        rows.append(obj)
                return rows

            def _wait_audit_rows(base, want=1, timeout=1.0):
                end = time.time() + timeout
                rows = []
                while time.time() < end:
                    rows = _ops_audit_rows()[base:]
                    if len(rows) >= want:
                        return rows
                    time.sleep(0.01)
                return rows

            def _adm_ops_bad_peer():
                code, _h, body = _admin_http(admin_port, f"/api/ops/events?peer={untrusted}&limit=20")
                try:
                    obj = json.loads(body.decode("utf-8"))
                except Exception:
                    return False, f"bad json {body[:80]!r}"
                ok1 = (code == 400 and obj.get("ok") is False and obj.get("error") == "bad_request"
                       and obj.get("detail") == "不是已信任设备")
                code2, _h2, body2 = _admin_http(admin_port, f"/api/peer/caps?peer={untrusted}")
                obj2 = json.loads(body2.decode("utf-8"))
                ok2 = code2 == 400 and obj2.get("ok") is False and obj2.get("error") == "bad_request"
                code3, _h3, body3 = _admin_http(admin_port, f"/api/ops/thumb?peer={untrusted}&id=e1")
                obj3 = json.loads(body3.decode("utf-8"))
                ok3 = code3 == 400 and obj3.get("ok") is False and obj3.get("error") == "bad_request"
                return ok1 and ok2 and ok3, f"{code}/{obj} {code2}/{obj2} {code3}/{obj3}"
            suite.run("ADM-OPS-1", "新路由非法/未信任 peer → 400 bad_request 不是已信任设备", _adm_ops_bad_peer)

            ops_svc.trust_store.upsert_trusted(_trust_rec(id_b, "trusted"))

            def _adm_ops_limit():
                for q in ("limit=0", "limit=51", "limit=abc", "limit=", "limit=1.5"):
                    code, _h, body = _admin_http(admin_port, f"/api/ops/events?peer={id_b.node_id}&{q}")
                    try:
                        obj = json.loads(body.decode("utf-8"))
                    except Exception:
                        return False, f"{q} bad json"
                    if not (code == 400 and obj.get("ok") is False and obj.get("error") == "bad_request"
                            and obj.get("detail") == "limit 必须是 1–50 的整数"):
                        return False, f"{q} -> {code} {obj}"
                return True
            suite.run("ADM-OPS-2", "新路由非法 limit（0/51/非数字/空/小数）→ 400", _adm_ops_limit)

            def _adm_ops_thumb_missing_id():
                code, _h, body = _admin_http(admin_port, f"/api/ops/thumb?peer={id_b.node_id}")
                obj = json.loads(body.decode("utf-8"))
                return (code == 400 and obj.get("ok") is False and obj.get("error") == "bad_request"), f"{code} {obj}"
            suite.run("ADM-OPS-3", "thumb 缺 id → 400", _adm_ops_thumb_missing_id)

            def _adm_ops_loopback():
                sent = []
                audit_path = ops_svc.audit.path
                before_audit = (len(audit_path.read_text(encoding="utf-8").splitlines())
                                if audit_path.exists() else 0)
                for path in ("/api/ops/events?peer=x&limit=20",
                             "/api/ops/thumb?peer=x&id=e",
                             "/api/peer/caps?peer=x",
                             "/api/ops/file/check?peer=x&id=ev1",
                             "/api/ops/file?peer=x&id=ev1"):
                    h = object.__new__(_AdminHandler)
                    h.client_address = ("192.0.2.10", 54321)
                    h.path = path
                    h._send_json = lambda status, obj, _sent=sent: _sent.append((status, obj))
                    h.do_GET()
                after_audit = (len(audit_path.read_text(encoding="utf-8").splitlines())
                               if audit_path.exists() else 0)
                good = (len(sent) == 5
                        and all(st == 403 and obj.get("ok") is False
                                and obj.get("error") == "forbidden"
                                and obj.get("detail") == "只允许本机访问"
                                for st, obj in sent)
                        and after_audit == before_audit)
                return good, f"sent={sent} audit_delta={after_audit - before_audit}"
            suite.run("ADM-OPS-4", "五个新路由非 127.0.0.1 → 403 只允许本机访问且不写审计", _adm_ops_loopback)

            def _adm_ops_events():
                orig = ops_mod.ops_call
                try:
                    ops_mod.ops_call = lambda svc, peer, op, args=None, timeout=5.0: {
                        "items": [{"id": "e1", "kind": "video", "createdAtMs": 1}], "count": 1}
                    code, _h, body = _admin_http(admin_port, f"/api/ops/events?peer={id_b.node_id}&limit=20")
                    obj = json.loads(body.decode("utf-8"))
                    if not (code == 200 and obj.get("ok") is True and obj.get("count") == 1
                            and len(obj.get("items") or []) == 1):
                        return False, f"success {code} {obj}"
                    for code_err, needle in (("forbidden", "看事件清单"),
                                             ("unreachable", "对方不在线或没响应"),
                                             ("rate_limited", "请求太频繁")):
                        def _raise(svc, peer, op, args=None, timeout=5.0, _c=code_err):
                            raise ops_mod.OpsError(_c, "x", 403)
                        ops_mod.ops_call = _raise
                        code, _h, body = _admin_http(admin_port, f"/api/ops/events?peer={id_b.node_id}&limit=20")
                        obj = json.loads(body.decode("utf-8"))
                        if not (code == 200 and obj.get("ok") is False and obj.get("error") == code_err
                                and needle in str(obj.get("detail") or "")):
                            return False, f"{code_err} -> {code} {obj}"
                    return True
                finally:
                    ops_mod.ops_call = orig
            suite.run("ADM-OPS-5", "/api/ops/events 成功/错误均 HTTP 200 + 中文原因映射", _adm_ops_events)

            def _adm_ops_thumb():
                orig = ops_mod.ops_thumb
                calls = []
                try:
                    def _ok(svc, peer, event_id, timeout=5.0):
                        calls.append(event_id)
                        return b"\xff\xd8\xff\xe0jpeg-bytes"
                    ops_mod.ops_thumb = _ok
                    path = f"/api/ops/thumb?peer={id_b.node_id}&id=ev-cache-1"
                    code1, hdr1, body1 = _admin_http(admin_port, path)
                    code2, hdr2, body2 = _admin_http(admin_port, path)
                    if not (code1 == 200 and code2 == 200
                            and body1 == body2 == b"\xff\xd8\xff\xe0jpeg-bytes"
                            and "image/jpeg" in hdr1.get("content-type", "")
                            and "no-store" in hdr1.get("cache-control", "")
                            and "max-age" not in hdr1.get("cache-control", "")
                            and len(calls) == 2):
                        return False, (f"ok {code1}/{code2} ct={hdr1.get('content-type')} "
                                       f"cc={hdr1.get('cache-control')} calls={len(calls)}")
                    def _deny_same_thumb(svc, peer, event_id, timeout=5.0):
                        raise ops_mod.OpsError("forbidden", "缺少授权：events.thumb", 403)
                    ops_mod.ops_thumb = _deny_same_thumb
                    code3, _h3, body3 = _admin_http(admin_port, path)
                    obj3 = json.loads(body3.decode("utf-8"))
                    if not (code3 == 403 and obj3.get("ok") is False and obj3.get("error") == "forbidden"):
                        return False, f"same-id revoke -> {code3} {obj3}"
                    for code_err, status in (("not_found", 404), ("forbidden", 403),
                                             ("rate_limited", 429), ("bad_request", 400),
                                             ("internal", 502)):
                        def _raise_err(svc, peer, event_id, timeout=5.0, _c=code_err):
                            raise ops_mod.OpsError(_c, "x", 500)
                        ops_mod.ops_thumb = _raise_err
                        code, _h, body = _admin_http(
                            admin_port, f"/api/ops/thumb?peer={id_b.node_id}&id=err-{code_err}")
                        obj = json.loads(body.decode("utf-8"))
                        if not (code == status and obj.get("ok") is False and obj.get("error") == code_err):
                            return False, f"{code_err} -> {code} {obj}"
                    return True
                finally:
                    ops_mod.ops_thumb = orig
            suite.run("ADM-OPS-6", "/api/ops/thumb：JPEG 200 + Cache-Control: no-store（每次实时取）+ 错误状态映射", _adm_ops_thumb)

            def _adm_peer_caps():
                orig = ops_mod.peer_caps_detail
                try:
                    ops_mod.peer_caps_detail = lambda svc, peer, timeout=5.0: {
                        "ok": True,
                        "caps": {"services": {"ui.display": {"state": "available"}},
                                 "limits": {"max_table_hops": 2}},
                        "caps_digest": "sha256:abc", "verified": None,
                        "checks": {"self_digest_ok": True, "matches_declaration": None, "reasons": []},
                        "node": {"name": "手机B", "node_status": "ready", "link_status": "up",
                                 "session_status": "active", "caps_revision": 1,
                                 "source": {"kind": "direct", "hops": 0}},
                    }
                    code, _h, body = _admin_http(admin_port, f"/api/peer/caps?peer={id_b.node_id}")
                    obj = json.loads(body.decode("utf-8"))
                    if not (code == 200 and obj.get("ok") is True and obj.get("verified") is None
                            and obj.get("node", {}).get("name") == "手机B"):
                        return False, f"success {code} {obj}"

                    def _raise_unreach(svc, peer, timeout=5.0):
                        raise ops_mod.OpsError("unreachable", "x", 0)
                    ops_mod.peer_caps_detail = _raise_unreach
                    code, _h, body = _admin_http(admin_port, f"/api/peer/caps?peer={id_b.node_id}")
                    obj = json.loads(body.decode("utf-8"))
                    if not (code == 200 and obj.get("ok") is False and obj.get("error") == "unreachable"
                            and obj.get("detail") == "对方不在线或没响应"):
                        return False, f"unreachable {code} {obj}"
                    return True
                finally:
                    ops_mod.peer_caps_detail = orig
            suite.run("ADM-OPS-7", "/api/peer/caps：恒 HTTP 200（成功结构 / 离线中文原因）", _adm_peer_caps)

            def _adm_ops_file_check_ok():
                orig = ops_mod.ops_file_chunk
                try:
                    calls = []
                    def _chunk(svc, peer, eid, off, ln, timeout=20.0):
                        calls.append((svc is ops_svc, peer, eid, off, ln))
                        return {"data": b"v", "size": 4096, "offset": 0,
                                "length": 1, "content_type": "video/mp4"}
                    ops_mod.ops_file_chunk = _chunk
                    base = len(_ops_audit_rows())
                    code, _h, body = _admin_http(
                        admin_port, f"/api/ops/file/check?peer={id_b.node_id}&id=ev-1")
                    obj = json.loads(body.decode("utf-8"))
                    rows = _ops_audit_rows()[base:]
                    if not (code == 200 and obj == {"ok": True, "size": 4096,
                                                    "content_type": "video/mp4"}):
                        return False, f"resp {code} {obj}"
                    if calls != [(True, id_b.node_id, "ev-1", 0, 1)]:
                        return False, f"calls={calls}"
                    if (len(rows) != 1 or rows[0].get("ok") is not True
                            or rows[0].get("count") != 1
                            or rows[0].get("peer_node_id") != id_b.node_id):
                        return False, f"audit={rows}"
                    return True
                finally:
                    ops_mod.ops_file_chunk = orig
            suite.run("ADM-OPS-8", "/api/ops/file/check 成功 → 200 {ok:true,size,content_type} + 恰好 1 条审计(count=1)", _adm_ops_file_check_ok)

            def _adm_ops_file_check_err():
                orig = ops_mod.ops_file_chunk
                try:
                    cases = [
                        ("forbidden", "缺少授权：events.file", "取原文件（events.file）"),
                        ("bad_request", "文件超过 200 MB 上限", "文件超过 200 MB 上限"),
                        ("bad_request", "offset 超出文件大小", "offset 超出文件大小"),
                        ("not_found", "无对应事件文件", "对方说没有这条数据"),
                        ("rate_limited", "请求太频繁", "请求太频繁，稍后再试"),
                        ("unreachable", "对方不在线或没响应", "对方不在线或没响应"),
                        ("internal", "读取文件失败", "对方处理出错"),
                    ]
                    for i, (code_err, msg, need) in enumerate(cases):
                        def _raise(svc, peer, eid, off, ln, timeout=20.0, _c=code_err, _m=msg):
                            raise ops_mod.OpsError(_c, _m, 400)
                        ops_mod.ops_file_chunk = _raise
                        base = len(_ops_audit_rows())
                        code, _h, body = _admin_http(
                            admin_port,
                            f"/api/ops/file/check?peer={id_b.node_id}&id=ev-chk-{i}")
                        obj = json.loads(body.decode("utf-8"))
                        rows = _ops_audit_rows()[base:]
                        if not (code == 200 and obj.get("ok") is False
                                and obj.get("error") == code_err
                                and need in str(obj.get("detail") or "")):
                            return False, f"{code_err} -> {code} {obj}"
                        if (len(rows) != 1 or rows[0].get("ok") is not False
                                or rows[0].get("error") != code_err
                                or rows[0].get("count") != 0):
                            return False, f"{code_err} audit={rows}"
                    return True
                finally:
                    ops_mod.ops_file_chunk = orig
            suite.run("ADM-OPS-9", "check 失败恒 200 + detail（file 专用 forbidden 文案 / bad_request 用 MU 原文）+ 恰好 1 条失败审计", _adm_ops_file_check_err)

            def _adm_ops_file_download_ok():
                orig = ops_mod.ops_file_chunk
                try:
                    data = b"0123456789"
                    for ctype, ext in (("video/mp4", "mp4"), ("audio/mp4", "m4a")):
                        calls = []
                        def _chunk(svc, peer, eid, off, ln, timeout=20.0,
                                   _ct=ctype, _data=data):
                            calls.append((eid, off, ln))
                            if off == 0:
                                return {"data": _data[:4], "size": len(_data),
                                        "offset": 0, "length": 4, "content_type": _ct}
                            return {"data": _data[off:], "size": len(_data),
                                    "offset": off, "length": len(_data) - off,
                                    "content_type": _ct}
                        ops_mod.ops_file_chunk = _chunk
                        base = len(_ops_audit_rows())
                        eid = f"ev-ok-{ext}"
                        code, hdrs, body = _admin_http(
                            admin_port, f"/api/ops/file?peer={id_b.node_id}&id={eid}")
                        rows = _wait_audit_rows(base)
                        if not (code == 200 and body == data):
                            return False, f"{ctype}: body {code} {body!r}"
                        if hdrs.get("content-type") != ctype:
                            return False, f"{ctype}: ct {hdrs.get('content-type')}"
                        cd = hdrs.get("content-disposition") or ""
                        want_cd = f'filename="event-{eid}.{ext}"'
                        if "attachment" not in cd or want_cd not in cd:
                            return False, f"{ctype}: cd {cd}"
                        if (hdrs.get("content-length") != str(len(data))
                                or hdrs.get("x-content-type-options") != "nosniff"
                                or "no-store" not in (hdrs.get("cache-control") or "")
                                or hdrs.get("connection") != "close"):
                            return False, f"{ctype}: hdrs={hdrs}"
                        if (len(rows) != 1 or rows[0].get("ok") is not True
                                or rows[0].get("op") != "events.file"
                                or rows[0].get("count") != len(data)):
                            return False, f"{ctype}: audit={rows}"
                        if (len(calls) != 2 or calls[0][1] != 0
                                or calls[0][2] != ops_mod.FILE_CHUNK_MAX
                                or calls[1][1] != 4 or calls[1][2] != len(data) - 4):
                            return False, f"{ctype}: calls={calls}"
                    return True
                finally:
                    ops_mod.ops_file_chunk = orig
            suite.run("ADM-OPS-10", "/api/ops/file 流式下载：200 头/正文（mp4/m4a）、两块拼装、Content-Disposition、恰好 1 条审计 count=总字节", _adm_ops_file_download_ok)

            def _adm_ops_file_first_errors():
                orig = ops_mod.ops_file_chunk
                try:
                    cases = [
                        ("forbidden", "缺少授权：events.file", 403, "取原文件（events.file）"),
                        ("bad_request", "文件超过 200 MB 上限", 400, "文件超过 200 MB 上限"),
                        ("bad_request", "offset 超出文件大小", 400, "offset 超出文件大小"),
                        ("not_found", "无对应事件文件", 404, "对方说没有这条数据"),
                        ("rate_limited", "请求太频繁", 429, "请求太频繁，稍后再试"),
                        ("unreachable", "对方不在线或没响应", 502, "对方不在线或没响应"),
                        ("internal", "读取文件失败", 502, "对方处理出错"),
                    ]
                    for i, (code_err, msg, want_status, need) in enumerate(cases):
                        def _raise(svc, peer, eid, off, ln, timeout=20.0,
                                   _c=code_err, _m=msg):
                            raise ops_mod.OpsError(_c, _m, 400)
                        ops_mod.ops_file_chunk = _raise
                        base = len(_ops_audit_rows())
                        code, hdrs, body = _admin_http(
                            admin_port,
                            f"/api/ops/file?peer={id_b.node_id}&id=ev-err-{i}")
                        try:
                            obj = json.loads(body.decode("utf-8"))
                        except Exception:
                            return False, f"{code_err}: non-json {code} {body[:80]!r}"
                        rows = _ops_audit_rows()[base:]
                        if not (code == want_status and obj.get("ok") is False
                                and obj.get("error") == code_err
                                and need in str(obj.get("detail") or "")):
                            return False, f"{code_err} -> {code} {obj}"
                        if "attachment" in (hdrs.get("content-disposition") or ""):
                            return False, f"{code_err}: unexpected attachment"
                        if (len(rows) != 1 or rows[0].get("ok") is not False
                                or rows[0].get("error") != code_err
                                or rows[0].get("count") != 0):
                            return False, f"{code_err}: audit={rows}"
                    return True
                finally:
                    ops_mod.ops_file_chunk = orig
            suite.run("ADM-OPS-11", "/api/ops/file 首块失败按 403/400/404/429/502 返回 JSON（不写下载头）+ 恰好 1 条失败审计", _adm_ops_file_first_errors)

            def _adm_ops_file_mid_failure():
                orig = ops_mod.ops_file_chunk
                try:
                    calls = []
                    def _chunk(svc, peer, eid, off, ln, timeout=20.0):
                        calls.append(off)
                        if off == 0:
                            return {"data": b"HEAD", "size": 10, "offset": 0,
                                    "length": 4, "content_type": "video/mp4"}
                        raise ops_mod.OpsError("unreachable", "对方不在线或没响应", 0)
                    ops_mod.ops_file_chunk = _chunk
                    base = len(_ops_audit_rows())
                    conn = http.client.HTTPConnection("127.0.0.1", admin_port, timeout=5.0)
                    try:
                        conn.request("GET", f"/api/ops/file?peer={id_b.node_id}&id=ev-mid")
                        resp = conn.getresponse()
                        status = resp.status
                        got = b""
                        try:
                            got = resp.read()
                        except http.client.IncompleteRead as exc:
                            got = exc.partial or b""
                        except Exception:
                            got = b""
                    finally:
                        conn.close()
                    rows = []
                    for _ in range(60):
                        rows = _ops_audit_rows()[base:]
                        if rows:
                            break
                        time.sleep(0.02)
                    if status != 200 or got != b"HEAD":
                        return False, f"status={status} got={got!r}"
                    if b"{" in got or b"ok" in got:
                        return False, f"json leaked into body: {got!r}"
                    if (len(rows) != 1 or rows[0].get("ok") is not False
                            or rows[0].get("error") != "unreachable"
                            or rows[0].get("count") != 4):
                        return False, f"calls={calls} audit={rows}"
                    return True
                finally:
                    ops_mod.ops_file_chunk = orig
            suite.run("ADM-OPS-12", "/api/ops/file 中途失败：已写头后只断连不写 JSON，恰好 1 条审计(count=已写字节)", _adm_ops_file_mid_failure)

            def _adm_ops_file_validation():
                orig = ops_mod.ops_file_chunk
                called = []
                try:
                    ops_mod.ops_file_chunk = lambda *a, **k: called.append((a, k)) or {
                        "data": b"x", "size": 1, "offset": 0, "length": 1,
                        "content_type": "video/mp4"}
                    bad_check_qs = [
                        (f"peer={untrusted}&id=ev1", untrusted),
                        (f"peer={id_b.node_id}&id=", id_b.node_id),
                        (f"peer={id_b.node_id}&id=..%2Fetc", id_b.node_id),
                        (f"peer={id_b.node_id}&id={'a' * 65}", id_b.node_id),
                        (f"peer={id_b.node_id}&id=has%20space", id_b.node_id),
                        (f"peer={ops_svc.identity.node_id}&id=ev1", ops_svc.identity.node_id),
                        ("peer=&id=", ""),
                    ]
                    for q, want_peer in bad_check_qs:
                        base = len(_ops_audit_rows())
                        code, _h, body = _admin_http(admin_port, f"/api/ops/file/check?{q}")
                        obj = json.loads(body.decode("utf-8"))
                        rows = _wait_audit_rows(base)
                        if not (code == 200 and obj.get("ok") is False
                                and obj.get("error") == "bad_request"
                                and obj.get("detail") == "事件编号不合法/不是已信任设备"):
                            return False, f"check {q} -> {code} {obj}"
                        if (len(rows) != 1 or rows[0].get("ok") is not False
                                or rows[0].get("op") != "events.file"
                                or rows[0].get("error") != "bad_request"
                                or rows[0].get("count") != 0
                                or rows[0].get("peer_node_id") != want_peer):
                            return False, f"check audit {q} -> {rows}"
                    bad_file_qs = [
                        (f"peer={untrusted}&id=ev1", "不是已信任设备", untrusted),
                        (f"peer={id_b.node_id}&id=bad%2Fid", "事件编号不合法", id_b.node_id),
                        (f"peer={id_b.node_id}&id=", "事件编号不合法", id_b.node_id),
                        (f"peer={id_b.node_id}&id={'a' * 65}", "事件编号不合法", id_b.node_id),
                        (f"peer={ops_svc.identity.node_id}&id=ev1", "不是已信任设备",
                         ops_svc.identity.node_id),
                        ("peer=&id=", "不是已信任设备", ""),
                    ]
                    for q, need, want_peer in bad_file_qs:
                        base = len(_ops_audit_rows())
                        code, _h, body = _admin_http(admin_port, f"/api/ops/file?{q}")
                        obj = json.loads(body.decode("utf-8"))
                        rows = _wait_audit_rows(base)
                        if not (code == 400 and obj.get("ok") is False
                                and obj.get("error") == "bad_request"
                                and obj.get("detail") == need):
                            return False, f"file {q} -> {code} {obj}"
                        if (len(rows) != 1 or rows[0].get("ok") is not False
                                or rows[0].get("op") != "events.file"
                                or rows[0].get("error") != "bad_request"
                                or rows[0].get("count") != 0
                                or rows[0].get("peer_node_id") != want_peer):
                            return False, f"file audit {q} -> {rows}"
                    if called:
                        return False, f"peer called for invalid requests: {called}"
                    return True
                finally:
                    ops_mod.ops_file_chunk = orig
            suite.run("ADM-OPS-13", "file/check 本地校验失败：正确响应 + 不调对端 + 各写恰好 1 条 bad_request 审计", _adm_ops_file_validation)

            def _adm_ops_page_download_markup():
                need = [
                    "原文件下载（每次下载请在手机上授权『取原文件』）",
                    "<th>原文件</th>",
                    'id="ops-dl-note"',
                    "data-dl-peer",
                    "data-dl-id",
                    "下载原文件",
                    "dl-file",
                    'colspan="7"',
                    "/api/ops/file/check?peer=",
                    "/api/ops/file?peer=",
                    "ops-dl-frame",
                    "setOpsDownloadNote",
                    "triggerOpsDownload",
                ]
                missing = [x for x in need if x not in ADMIN_PAGE]
                bad = 'colspan="6"' in ADMIN_PAGE
                return (not missing and not bad), f"missing={missing} colspan6={bad}"
            suite.run("ADM-OPS-14", "管理页 7 列 + 原文件下载按钮/独立提示/隐藏 iframe + check 先行 + colspan=7", _adm_ops_page_download_markup)

            def _adm_ops_file_detail():
                d_thumb = _ops_detail("forbidden", "events.thumb")
                d_list = _ops_detail("forbidden", "events.list")
                d_file = _ops_detail("forbidden", "events.file")
                ok = ("看缩略图" in d_thumb and "看事件清单" in d_list
                      and "取原文件（events.file）" in d_file
                      and "看事件清单" not in d_file)
                mapping = {"forbidden": 403, "not_found": 404, "rate_limited": 429,
                           "bad_request": 400, "internal": 502, "unreachable": 502}
                ok2 = all(_ops_http_status(k) == v for k, v in mapping.items())
                return ok and ok2, f"d_file={d_file} mapping_ok={ok2}"
            suite.run("ADM-OPS-15", "_ops_detail forbidden 按 op 文案（含 events.file）+ _ops_http_status 映射", _adm_ops_file_detail)

            def _adm_ops_fix1_js_markers():
                need = [
                    "function fmtDownloadSize(n)",
                    "fmtDownloadSize(size)",
                    "function pickDefaultOpsPeer(rows, currentId)",
                    "function syncOpsDefaultPeer(s)",
                    'linkById[r.node_id] === "up"',
                    'sel.value = pickDefaultOpsPeer(rows, "")',
                    "if (state) syncOpsDefaultPeer(state);",
                ]
                missing = [x for x in need if x not in ADMIN_PAGE]
                old_raw_note = 'isFinite(size) ? size : "?"' in ADMIN_PAGE
                old_peer_push = ('out.push({ id: r.node_id, name: r.name || '
                                 'String(r.node_id).slice(0, 8) });') in ADMIN_PAGE
                ok = (not missing and not old_raw_note and not old_peer_push)
                return ok, f"missing={missing} old_raw_note={old_raw_note} old_peer_push={old_peer_push}"
            suite.run("ADM-OPS-16", "fix1 页面标记：S-1 下载提示走 fmtDownloadSize(fmtBytes) + S-2 默认设备在线优先且保在线选择", _adm_ops_fix1_js_markers)

        finally:
            try:
                admin_srv.shutdown()
            except Exception:
                pass
            try:
                admin_srv.server_close()
            except Exception:
                pass
            try:
                admin_th.join(timeout=2.0)
            except Exception:
                pass
            try:
                ops_svc.stop_network()
            except Exception:
                pass

    print(f"SELFTEST PASS={suite.passed} FAIL={suite.failed}", flush=True)
    return 0 if suite.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())