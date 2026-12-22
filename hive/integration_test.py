# -*- coding: utf-8 -*-
"""HiveLink v0 Assistant 双实例端到端测试（AC-A4..A9 真实进程闭环）。

运行：<venv-python> hive/integration_test.py
末行：INTEGRATION PASS=<n> FAIL=<m>，退出码 0/1。
结束后清理两个进程与临时数据目录，日志保留在 .dsh-dev/hive-a/。
"""
from __future__ import annotations

import copy
import http.client
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Windows 控制台可能是 GBK：测试输出里有非 GBK 字符（如「↔」），不重设编码会
# 在打印时抛 UnicodeEncodeError 把整轮测试打断（用户看到的"未捕获异常"）。
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive  # noqa: F401,E402  (bootstrap _vendor)
from hive import caps as caps_mod  # noqa: E402
from hive.admin import ADMIN_PAGE  # noqa: E402
from hive.identity import (  # noqa: E402
    display_fingerprint,
    fingerprint_from_cert_der,
    load_or_create_identity,
)
from hive.table import sign_statement  # noqa: E402
from hive.wire import RawHttpConnection, envelope, json_bytes, now_ms  # noqa: E402

LOG_DIR = ROOT / ".dsh-dev" / "hive-a"
UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
SAS_RE = re.compile(r"^[0-9A-F]{4}-[0-9A-F]{4}$")


class Checks:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures: List[str] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        if cond:
            self.passed += 1
            print(f"[PASS] {name}" + (f" — {detail}" if detail else ""), flush=True)
            return True
        self.failed += 1
        self.failures.append(name + (f": {detail}" if detail else ""))
        print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""), flush=True)
        return False

    def section(self, title: str) -> None:
        print(f"\n--- {title} ---", flush=True)


def free_tcp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def admin_url(port: int, path: str) -> str:
    return f"http://127.0.0.1:{port}{path}"


def admin_get(port: int, path: str, timeout: float = 8.0) -> Tuple[int, Any]:
    req = urllib.request.Request(admin_url(port, path), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8"))
            return resp.status, raw.decode("utf-8")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, raw.decode("utf-8", "replace")


def admin_post(port: int, path: str, body: Dict[str, Any], timeout: float = 20.0) -> Tuple[int, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(admin_url(port, path), data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, raw.decode("utf-8", "replace")


def wait_until(fn, timeout: float = 10.0, interval: float = 0.2):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as exc:
            last = exc
        time.sleep(interval)
    return last


def state(inst: Any) -> Dict[str, Any]:
    port = inst.admin if hasattr(inst, "admin") else inst["admin"]
    code, data = admin_get(port, "/api/state")
    if code != 200 or not isinstance(data, dict):
        raise RuntimeError(f"admin state failed: {code} {data}")
    return data


class Instance:
    def __init__(self, name: str, main: int, admin: int, disc: int, data_dir: Path, log_path: Path,
                 caps_revision: int = 1):
        self.name = name
        self.main = main
        self.admin = admin
        self.disc = disc
        self.data_dir = data_dir
        self.log_path = log_path
        self.caps_revision = int(caps_revision)
        self.proc: Optional[subprocess.Popen] = None
        self.log_fh = None

    def start(self) -> None:
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        self.log_fh = open(self.log_path, "wb")
        cmd = [
            sys.executable, str(ROOT / "hive" / "run_hive.py"),
            "--port", str(self.main),
            "--admin-port", str(self.admin),
            "--discovery-port", str(self.disc),
            "--data-dir", str(self.data_dir),
            "--name", self.name,
            "--pair-port", "0",
            "--caps-revision", str(self.caps_revision),
        ]
        self.proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env,
                                     stdout=self.log_fh, stderr=subprocess.STDOUT)

    def wait_ready(self, timeout: float = 15.0) -> Dict[str, Any]:
        def _ok():
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"{self.name} 进程提前退出 rc={self.proc.returncode}")
            code, data = admin_get(self.admin, "/api/health", timeout=1.0)
            if code == 200 and isinstance(data, dict) and data.get("ok"):
                st = state(self)
                if st["self"].get("node_status") == "ready":
                    return st
            return None
        res = wait_until(_ok, timeout=timeout, interval=0.2)
        if not isinstance(res, dict):
            raise RuntimeError(f"{self.name} 启动超时: {res}")
        return res

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                if os.name == "nt":
                    self.proc.terminate()
                else:
                    self.proc.send_signal(signal.SIGTERM)
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
                except Exception:
                    pass
        if self.log_fh is not None:
            try:
                self.log_fh.close()
            except Exception:
                pass
            self.log_fh = None


def _load_cert(path: Path) -> str:
    return path.read_text(encoding="ascii")


def make_client_ctx(cert_file: Path, key_file: Path, cafile: Path,
                    tls12_only: bool = False, with_cert: bool = True,
                    verify: bool = True) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if tls12_only:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    else:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED if verify else ssl.CERT_NONE
    if with_cert:
        ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    if verify:
        ctx.load_verify_locations(cadata=_load_cert(cafile))
    return ctx


def make_pair_client_ctx() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def raw_connect(host: str, port: int, ctx: ssl.SSLContext, timeout: float = 4.0) -> RawHttpConnection:
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    tls = ctx.wrap_socket(sock, server_hostname=None)
    return RawHttpConnection(tls, host, port, timeout=timeout)


def parse_http_body(raw: bytes) -> Any:
    if not raw:
        return None
    return json.loads(raw.decode("utf-8"))


def raw_request(conn: RawHttpConnection, method: str, path: str,
                body: Optional[Dict[str, Any]] = None, timeout: float = 4.0) -> Tuple[int, Any]:
    conn.sock.settimeout(timeout)
    if method == "GET":
        status, _hdrs, raw = conn.request_bytes("GET", path, None, close=False)
    else:
        payload = json_bytes(envelope(body or {})) if body is not None else None
        status, _hdrs, raw = conn.request_bytes(method, path, payload, close=False)
    return status, parse_http_body(raw)


def stdlib_https_request(host: str, port: int, ctx: ssl.SSLContext,
                         method: str, path: str, body: bytes) -> Tuple[int, bytes]:
    """Python 标准库 http.client 请求（专门覆盖 Connection: close 响应体完整性）。"""
    conn = http.client.HTTPSConnection(host, int(port), context=ctx, timeout=5.0)
    try:
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def parse_content_length(head: bytes) -> Optional[int]:
    for line in head.split(b"\r\n")[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            if k.strip().lower() == b"content-length":
                try:
                    return int(v.strip())
                except ValueError:
                    return None
    return None


def body_of(obj: Any) -> Any:
    if isinstance(obj, dict) and "body" in obj and ("proto" in obj or "message_id" in obj):
        return obj["body"]
    return obj


def error_code_of(obj: Any) -> str:
    if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
        return str(obj["error"].get("code") or "")
    return ""


def pair_instances(initiator: Instance, target: Instance, timeout: float = 12.0) -> Tuple[bool, str]:
    """通过管理 API 完成一次完整的双向确认配对（initiator 发起，target 开窗确认）。"""
    c_open, opened = admin_post(target.admin, "/api/pair/open", {})
    if c_open != 200 or not isinstance(opened, dict) or "pair_port" not in opened or "code" not in opened:
        return False, f"open {c_open} {opened}"
    pair_port = int(opened["pair_port"])
    pair_code = str(opened["code"])
    try:
        c_start, started = admin_post(initiator.admin, "/api/pair/start",
                                      {"address": f"127.0.0.1:{pair_port}", "code": pair_code})
        if c_start != 200 or not isinstance(started, dict) or not started.get("pair_id"):
            return False, f"start {c_start} {started}"
        pair_id = str(started["pair_id"])
        c_conf, conf = admin_post(target.admin, "/api/pair/confirm", {"pair_id": pair_id})
        if c_conf != 200:
            return False, f"target confirm {c_conf} {conf}"
        init_id = state(initiator)["self"]["node_id"]
        target_id = state(target)["self"]["node_id"]

        def _both_trusted():
            try:
                ti = any(t.get("node_id") == target_id and t.get("trust_status") == "trusted"
                         for t in state(initiator).get("trust", []))
                tt = any(t.get("node_id") == init_id and t.get("trust_status") == "trusted"
                         for t in state(target).get("trust", []))
                if ti and tt:
                    return True
                admin_post(initiator.admin, "/api/pair/confirm", {"pair_id": pair_id})
            except Exception:
                return False
            return False

        ok = bool(wait_until(_both_trusted, timeout=timeout, interval=0.25))
        return ok, "" if ok else "trust timeout"
    finally:
        try:
            admin_post(target.admin, "/api/pair/close", {})
        except Exception:
            pass


def identity_payload(ident, code: str, nonce: str) -> Dict[str, Any]:
    return {
        "code": code,
        "proto": "hive/0.1",
        "node_id": ident.node_id,
        "name": ident.name,
        "identity_public_key": ident.identity_public_key,
        "key_fingerprint": ident.key_fingerprint,
        "key_version": ident.key_version,
        "identity_certificate": ident.cert_pem,
        "nonce_a": nonce,
        "main_port": 0,
    }


def scan_private_key_leaks(data_dirs: List[Path], response_text: str, log_text: str) -> Tuple[bool, str]:
    for d in data_dirs:
        key_path = d / "identity_key.pem"
        if not key_path.exists():
            continue
        key_text = key_path.read_text(encoding="utf-8")
        body = "".join(line.strip() for line in key_text.splitlines() if not line.startswith("-----"))
        sample = body[:44]
        for f in d.rglob("*"):
            if not f.is_file():
                continue
            if f.name.endswith(".tmp"):
                continue
            try:
                if f.resolve() == key_path.resolve():
                    continue
                raw = f.read_bytes()
            except FileNotFoundError:
                continue  # 子进程原子写临时文件在扫描间隙被改名，跳过
            if b"BEGIN PRIVATE KEY" in raw or b"END PRIVATE KEY" in raw:
                return False, f"私钥 PEM 出现在 {f.relative_to(ROOT)}"
            if sample and sample.encode("ascii") in raw:
                return False, f"私钥片段出现在 {f.relative_to(ROOT)}"
        if sample and sample in response_text:
            return False, "私钥片段出现在响应中"
        if sample and sample in log_text:
            return False, "私钥片段出现在日志中"
    return True, "ok"


def main() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp_root = LOG_DIR / f"integration-{stamp}-{os.getpid()}"
    tmp_root.mkdir(parents=True, exist_ok=True)
    checks = Checks()
    instances: List[Instance] = []
    log_paths: List[Path] = []
    response_dump: List[Any] = []
    keep = None
    keep2 = None

    def record_admin(resp: Any) -> Any:
        response_dump.append(resp)
        return resp

    try:
        main_a, main_b = free_tcp_port(), free_tcp_port()
        admin_a, admin_b = free_tcp_port(), free_tcp_port()
        disc_port = free_udp_port()
        # 避免极小概率碰撞
        while len({main_a, main_b, admin_a, admin_b}) < 4:
            main_a, main_b = free_tcp_port(), free_tcp_port()
            admin_a, admin_b = free_tcp_port(), free_tcp_port()

        dir_a, dir_b, dir_c = tmp_root / "A", tmp_root / "B", tmp_root / "C"
        log_a = LOG_DIR / f"integration-{stamp}-A.log"
        log_b = LOG_DIR / f"integration-{stamp}-B.log"
        log_paths.extend([log_a, log_b])
        A = Instance("Alice", main_a, admin_a, disc_port, dir_a, log_a)
        B = Instance("Bob", main_b, admin_b, disc_port, dir_b, log_b, caps_revision=2)
        instances = [A, B]
        A.start()
        B.start()
        st_a, st_b = A.wait_ready(), B.wait_ready()
        id_a = st_a["self"]["node_id"]; id_b = st_b["self"]["node_id"]

        checks.section("AC-A1 / A3 / A10 基础身份、管理页与指纹显示")
        checks.check("A/B 节点已启动且 ready", True, f"A={id_a[:8]} B={id_b[:8]}")
        checks.check("node_id 为标准 UUIDv4", bool(UUID4_RE.match(id_a) and UUID4_RE.match(id_b)))
        fp_a = st_a["self"]["key_fingerprint"]; fp_b = st_b["self"]["key_fingerprint"]
        checks.check("key_fingerprint 格式 sha256:+64hex", bool(fp_a.startswith("sha256:") and len(fp_a) == 71))
        checks.check("界面短指纹 16 位 hex 分 4-4 组",
                     st_a["self"]["key_fingerprint_display"] == display_fingerprint(fp_a)
                     and bool(re.match(r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$",
                                       st_a["self"]["key_fingerprint_display"])))
        page_status, page_html = record_admin(admin_get(admin_a, "/"))
        checks.check("管理页 GET / 返回 200 且不暴露文件服务", page_status == 200 and "蜂群 HiveLink" in page_html)
        checks.check("管理页含 identity/发现/配对/信任/节点表区块",
                     all(k in page_html for k in ("本机身份", "发现设备", "配对窗口", "添加设备", "信任设备", "节点表")))
        checks.check("管理页节点表含「能力表冲突」标记与 caps rev 展示",
                     "能力表冲突" in page_html and "caps rev" in page_html)
        checks.check("identity.json 无私钥", b"PRIVATE KEY" not in (dir_a / "identity.json").read_bytes())

        checks.section("AC-A4 发现：同 discovery 端口、广播互见、忽略非 hive-announce")
        def discovered_ok():
            sa, sb = state(A), state(B)
            da = [d for d in sa["discovered"] if d["node_id"] == id_b]
            db = [d for d in sb["discovered"] if d["node_id"] == id_a]
            if da and db:
                return sa, sb, da[0], db[0]
            return None
        disc_res = wait_until(discovered_ok, timeout=10.0, interval=0.25)
        ok_disc = isinstance(disc_res, tuple)
        checks.check("两实例通过同一 UDP 端口互相发现", ok_disc)
        if ok_disc:
            sa, sb, da, db = disc_res
            checks.check("发现列表字段含地址/主端口/pairing/last_heard_ms",
                         da["address"] == "127.0.0.1" and da["port"] == main_b
                         and isinstance(da["last_heard_ms"], int) and da["pairing"] is False
                         and db["address"] == "127.0.0.1" and db["port"] == main_a)
        # 注入 mu-announce 与畸形 hive-announce，确认不进入发现列表
        fake_id = str(uuid.uuid4())
        try:
            us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            us.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            msg = json.dumps({"t": "mu-announce", "id": fake_id, "name": "MU", "port": 8899, "ts": now_ms()}).encode()
            try:
                us.sendto(msg, ("255.255.255.255", disc_port))
            except OSError:
                pass
            try:
                us.sendto(msg, ("127.0.0.1", disc_port))
            except OSError:
                pass
            bad = json.dumps({"t": "hive-announce", "v": 0, "proto": "hive/0.1",
                              "node_id": fake_id, "name": "bad"}).encode()
            try:
                us.sendto(bad, ("255.255.255.255", disc_port))
            except OSError:
                pass
            us.close()
        except Exception:
            pass
        time.sleep(1.0)
        sa2, sb2 = state(A), state(B)
        checks.check("忽略 mu-announce 与畸形 hive-announce",
                     all(d["node_id"] != fake_id for d in sa2["discovered"] + sb2["discovered"]))

        # 准备权限上下文用于 TLS 拒绝测试
        a_cert, a_key = dir_a / "identity_cert.pem", dir_a / "identity_key.pem"
        b_cert, b_key = dir_b / "identity_cert.pem", dir_b / "identity_key.pem"
        untrusted_ident = load_or_create_identity(dir_c, name_override="Eve")
        c_cert, c_key = untrusted_ident.cert_path, untrusted_ident.key_path

        checks.section("AC-A6 配对前 TLS 拒绝：TLS1.2 / 无客户端证书 / 未信任证书")
        # TLS 1.2 客户端 -> 主端口
        tls12_ok = False
        try:
            ctx12 = make_client_ctx(a_cert, a_key, b_cert, tls12_only=True, verify=False)
            c12 = raw_connect("127.0.0.1", main_b, ctx12, timeout=3.0)
            try:
                st12, _ = raw_request(c12, "GET", "/hive/v0/whoami")
                tls12_ok = (st12 == 200)
            except Exception:
                tls12_ok = False
            finally:
                c12.close()
        except Exception:
            tls12_ok = False
        checks.check("TLS 1.2 客户端连接主端口失败", not tls12_ok)
        # 无客户端证书 -> 主端口
        nocert_ok = False
        try:
            ctx_n = make_client_ctx(a_cert, a_key, b_cert, with_cert=False, verify=False)
            cn = raw_connect("127.0.0.1", main_b, ctx_n, timeout=3.0)
            try:
                stn, _ = raw_request(cn, "GET", "/hive/v0/whoami")
                nocert_ok = (stn == 200)
            except Exception:
                nocert_ok = False
            finally:
                cn.close()
        except Exception:
            nocert_ok = False
        checks.check("无客户端证书访问主端口被拒", not nocert_ok)
        # 未信任客户端证书 -> 主端口
        untrusted_ok = False
        try:
            ctx_u = make_client_ctx(c_cert, c_key, b_cert, with_cert=True, verify=False)
            cu = raw_connect("127.0.0.1", main_b, ctx_u, timeout=3.0)
            try:
                stu, _ = raw_request(cu, "GET", "/hive/v0/whoami")
                untrusted_ok = (stu == 200)
            except Exception:
                untrusted_ok = False
            finally:
                cu.close()
        except Exception:
            untrusted_ok = False
        checks.check("未信任客户端访问主端口被拒", not untrusted_ok)

        checks.section("AC-A5 配对：窗口/发现/双方各自确认/一次性/关闭端口")
        code_open, res_open = record_admin(admin_post(admin_b, "/api/pair/open", {}))
        checks.check("B 打开配对窗口返回 code/pair_port/expires_at",
                     code_open == 200 and isinstance(res_open, dict)
                     and re.fullmatch(r"\d{6}", str(res_open.get("code")))
                     and isinstance(res_open.get("pair_port"), int))
        pair_code = str(res_open["code"]); pair_port = int(res_open["pair_port"])
        sb_open = state(B)
        checks.check("管理状态显示窗口开启与 6 位码",
                     sb_open["pairing"]["window_open"] and sb_open["pairing"]["code"] == pair_code
                     and sb_open["pairing"]["pair_port"] == pair_port
                     and sb_open["pairing"]["expires_at"] > now_ms())
        def disc_pairing_ok():
            for d in state(A)["discovered"]:
                if d["node_id"] == id_b and d["pairing"] and d["pair_port"] == pair_port:
                    return d
            return None
        d_pair = wait_until(disc_pairing_ok, timeout=8.0, interval=0.2)
        checks.check("A 发现到 B 的 pairing=true 与 pair_port", isinstance(d_pair, dict))

        # D1 回归：配对端口响应均为 Connection: close，用标准库 http.client 必须读全响应体
        pair_std_ok = True
        pair_std_detail = ""
        try:
            pair_ctx_std = make_pair_client_ctx()
            for _i in range(5):
                stp, rawp = stdlib_https_request("127.0.0.1", pair_port, pair_ctx_std,
                                                 "POST", "/hive/v0/pair/nope", b'{"x":1}')
                objp = parse_http_body(rawp) if rawp else None
                if not (stp == 404 and rawp and isinstance(objp, dict)
                        and error_code_of(objp) == "not_found"):
                    pair_std_ok = False
                    pair_std_detail = f"iter={_i} status={stp} bytes={len(rawp or b'')}"
                    break
        except Exception as exc:
            pair_std_ok = False
            pair_std_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：配对端口 404 关闭型响应 5 次完整可解析（http.client）",
                     pair_std_ok, pair_std_detail)

        # 配对端口协议限制：TLS 1.2 失败；其它路径 404/403
        pair_tls12_fail = False
        try:
            ctxp12 = make_client_ctx(a_cert, a_key, b_cert, tls12_only=True, verify=False)
            cp12 = raw_connect("127.0.0.1", pair_port, ctxp12, timeout=3.0)
            cp12.close()
        except Exception:
            pair_tls12_fail = True
        checks.check("配对端口拒绝 TLS 1.2", pair_tls12_fail)
        pair_other_status = None
        try:
            pc = raw_connect("127.0.0.1", pair_port, make_pair_client_ctx(), timeout=3.0)
            try:
                pair_other_status, pair_other_obj = raw_request(pc, "GET", "/hive/v0/whoami")
            finally:
                pc.close()
        except Exception as exc:
            pair_other_status = f"error:{type(exc).__name__}"
        checks.check("配对端口只挂 /pair/*（其它路径 404/403）",
                     pair_other_status in (403, 404))

        code_start, res_start = record_admin(admin_post(admin_a, "/api/pair/start",
                                                        {"address": f"127.0.0.1:{pair_port}", "code": pair_code}))
        if code_start != 200:
            checks.check("A 发起 pair/begin 成功", False, f"{code_start} {res_start}")
            raise RuntimeError("pairing happy path failed at start")
        checks.check("A 发起配对成功并显示 SAS/对端信息",
                     code_start == 200 and res_start.get("state") == "awaiting_confirm"
                     and bool(SAS_RE.match(str(res_start.get("sas", ""))))
                     and res_start.get("peer", {}).get("node_id") == id_b)
        pair_id = res_start["pair_id"]
        sas_a = res_start["sas"]
        sb_pending = state(B)
        pend = [p for p in sb_pending["pairing"]["pending"] if p["pair_id"] == pair_id]
        checks.check("B 端待确认列表出现同一 pair_id 与相同 SAS",
                     bool(pend) and pend[0]["sas"] == sas_a and pend[0]["peer"]["node_id"] == id_a)
        # 只有 A 确认：B 未确认，不得写信任记录
        code_a1, res_a1 = record_admin(admin_post(admin_a, "/api/pair/confirm", {"pair_id": pair_id}))
        time.sleep(0.7)
        trust_a_mid = state(A)["trust"]; trust_b_mid = state(B)["trust"]
        checks.check("只确认一方时不写任何信任记录",
                     code_a1 == 200 and res_a1.get("state") == "awaiting_confirm"
                     and not any(t["node_id"] == id_b for t in trust_a_mid)
                     and not any(t["node_id"] == id_a for t in trust_b_mid))
        # B 确认
        code_bc, res_bc = record_admin(admin_post(admin_b, "/api/pair/confirm", {"pair_id": pair_id}))
        checks.check("B 侧确认返回 confirmed_peer",
                     code_bc == 200 and res_bc.get("state") == "confirmed_peer")
        # A 再确认（或后台重试）拿到 sig_b 并写信任
        time.sleep(0.2)
        code_a2, res_a2 = record_admin(admin_post(admin_a, "/api/pair/confirm", {"pair_id": pair_id}))
        checks.check("A 收到 sig_b 验签并写信任（state=trusted）",
                     code_a2 == 200 and res_a2.get("state") == "trusted")
        def both_trusted():
            ta = state(A)["trust"]; tb = state(B)["trust"]
            if (any(t["node_id"] == id_b and t["trust_status"] == "trusted" for t in ta)
                    and any(t["node_id"] == id_a and t["trust_status"] == "trusted" for t in tb)):
                return ta, tb
            return None
        bt = wait_until(both_trusted, timeout=5.0, interval=0.2)
        checks.check("双方各自原子写入 trust 记录", isinstance(bt, tuple))
        checks.check("trust 文件落盘 trust/<uuid>.json",
                     (dir_a / "trust" / f"{id_b}.json").exists()
                     and (dir_b / "trust" / f"{id_a}.json").exists())
        # 重放旧 pair_id
        replay_status = None
        try:
            rp = raw_connect("127.0.0.1", pair_port, make_pair_client_ctx(), timeout=3.0)
            try:
                replay_status, replay_obj = raw_request(rp, "POST", "/hive/v0/pair/accept",
                                                        {"pair_id": pair_id, "sig_a": "AAAA", "confirmed": True})
            finally:
                rp.close()
        except Exception:
            replay_status = "error"
        checks.check("重放旧 pair_id 被拒（410/403 等，不接受）",
                     replay_status in (400, 403, 409, 410))
        # 关闭窗口后端口不可连
        code_cl, res_cl = record_admin(admin_post(admin_b, "/api/pair/close", {}))
        time.sleep(0.3)
        closed_ok = False
        try:
            s = socket.create_connection(("127.0.0.1", pair_port), timeout=1.5)
            s.close()
        except OSError:
            closed_ok = True
        checks.check("关闭窗口后配对端口不可连接",
                     code_cl == 200 and res_cl.get("closed") is True
                     and state(B)["pairing"]["window_open"] is False and closed_ok)

        checks.section("AC-A6/7 mTLS 互读 whoami/caps/ping 与 /ops 404")
        # 建立 A→B 的 keep-alive mTLS 连接（后续撤销测试复用同一条连接）
        ctx_ab = make_client_ctx(a_cert, a_key, b_cert, verify=True)
        keep = raw_connect("127.0.0.1", main_b, ctx_ab, timeout=5.0)  # type: ignore[assignment]
        keep_status, keep_who = raw_request(keep, "GET", "/hive/v0/whoami")
        who_body = body_of(keep_who)
        checks.check("A 通过 mTLS 读取 B whoami（身份/名称/指纹/状态）",
                     keep_status == 200 and who_body.get("node_id") == id_b
                     and who_body.get("name") == "Bob"
                     and who_body.get("key_version") == 1
                     and who_body.get("key_fingerprint") == fp_b
                     and who_body.get("node_status") == "ready"
                     and "battery" in who_body.get("status", {}))
        st_caps, caps_env = raw_request(keep, "GET", "/hive/v0/caps")
        caps_body = body_of(caps_env)
        checks.check("GET /caps 字段齐全且 digest 可复算",
                     st_caps == 200 and caps_body.get("caps_schema_version") == 1
                     and caps_body.get("caps_revision", 0) >= 1
                     and caps_body.get("services", {}).get("ui.display", {}).get("state") == "available"
                     and "limits" in caps_body
                     and caps_body.get("caps_digest") == caps_mod.compute_caps_digest(caps_body))
        st_ping, ping_env = raw_request(keep, "GET", "/hive/v0/ping")
        checks.check("GET /ping 在已认证连接上可用", st_ping == 200 and body_of(ping_env).get("ok") is True)

        # D1 回归：标准库 http.client 读主端口 Connection: close 响应体
        kr_bad = 0
        kr_detail = ""
        try:
            for _i in range(5):
                stk, rawk = stdlib_https_request("127.0.0.1", main_b, ctx_ab,
                                                 "POST", "/hive/v0/key/rotate", b"{}")
                objk = parse_http_body(rawk) if rawk else None
                if not (stk == 404 and rawk and isinstance(objk, dict)
                        and error_code_of(objk) == "not_found"):
                    kr_bad += 1
                    kr_detail = f"iter={_i} status={stk} bytes={len(rawk or b'')}"
        except Exception as exc:
            kr_bad = 5
            kr_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：主端口 /key/rotate 404 关闭型响应 5 次完整（http.client）",
                     kr_bad == 0, kr_detail)

        ops_std_ok = False
        ops_std_detail = ""
        try:
            sto, rawo = stdlib_https_request("127.0.0.1", main_b, ctx_ab,
                                             "POST", "/hive/v0/ops", b'{"dummy":true}')
            objo = parse_http_body(rawo) if rawo else None
            ops_std_ok = (sto == 404 and bool(rawo) and isinstance(objo, dict)
                          and error_code_of(objo) == "not_found")
            if not ops_std_ok:
                ops_std_detail = f"status={sto} bytes={len(rawo or b'')}"
        except Exception as exc:
            ops_std_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：主端口 /ops 404 响应体完整（http.client）",
                     ops_std_ok, ops_std_detail)

        # 请求头与请求体分两次写、隔 50ms：服务端仍必须回完整 404 JSON
        split_ok = False
        split_detail = ""
        try:
            ss = socket.create_connection(("127.0.0.1", main_b), timeout=5.0)
            tt = ctx_ab.wrap_socket(ss, server_hostname=None)
            tt.settimeout(5.0)
            req_body = b"{}"
            hdrs = (f"POST /hive/v0/key/rotate HTTP/1.1\r\nHost: 127.0.0.1:{main_b}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(req_body)}\r\n"
                    "Connection: close\r\n\r\n").encode("ascii")
            tt.sendall(hdrs)
            time.sleep(0.05)
            tt.sendall(req_body)
            chunks = []
            while True:
                try:
                    part = tt.recv(4096)
                except (ssl.SSLError, socket.timeout):
                    break
                if not part:
                    break
                chunks.append(part)
            try:
                tt.close()
            except Exception:
                pass
            raw_resp = b"".join(chunks)
            head, sep, resp_body = raw_resp.partition(b"\r\n\r\n")
            clen = parse_content_length(head) if sep else None
            if (sep and head.startswith(b"HTTP/1.1 404") and clen is not None
                    and len(resp_body) == clen and clen > 0):
                obj_split = json.loads(resp_body.decode("utf-8"))
                split_ok = error_code_of(obj_split) == "not_found"
            else:
                split_detail = (f"bytes={len(raw_resp)} sep={bool(sep)} clen={clen} "
                                f"bodylen={len(resp_body) if sep else -1}")
        except Exception as exc:
            split_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：请求头/体分两次发送（隔 50ms）仍收到完整 404 JSON",
                     split_ok, split_detail)

        bye_std_ok = False
        bye_std_detail = ""
        try:
            stb, rawb = stdlib_https_request("127.0.0.1", main_b, ctx_ab,
                                             "POST", "/hive/v0/bye", b'{"reason":"d1-regression"}')
            objb = parse_http_body(rawb) if rawb else None
            bodyb = body_of(objb)
            bye_std_ok = (stb == 200 and bool(rawb) and isinstance(bodyb, dict)
                          and bodyb.get("ok") is True)
            if not bye_std_ok:
                bye_std_detail = f"status={stb} bytes={len(rawb or b'')} body={bodyb}"
        except Exception as exc:
            bye_std_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：主端口 /bye 200 关闭型响应体完整（http.client）",
                     bye_std_ok, bye_std_detail)

        # 反向 B→A 读 whoami
        b_ok = False
        try:
            ctx_ba = make_client_ctx(b_cert, b_key, a_cert, verify=True)
            ca = raw_connect("127.0.0.1", main_a, ctx_ba, timeout=4.0)
            try:
                stba, wba = raw_request(ca, "GET", "/hive/v0/whoami")
                b_ok = (stba == 200 and body_of(wba).get("node_id") == id_a)
            finally:
                ca.close()
        except Exception:
            b_ok = False
        checks.check("B 反向 mTLS 也能读取 A whoami", b_ok)
        # /ops 404
        ops_status, ops_obj = raw_request(keep, "POST", "/hive/v0/ops", {"dummy": True})
        checks.check("v0 的 /ops 返回 404 not_found", ops_status == 404 and error_code_of(ops_obj) == "not_found")
        # 关闭后再打开 keepalive? 注意上面 POST /ops 未关闭连接（我们的服务对 POST error close=True 会关闭连接！）
        # 为了 AC-A9 的同连接测试，重新建立一条 keep-alive 连接。
        try:
            keep.close()
        except Exception:
            pass
        keep = raw_connect("127.0.0.1", main_b, ctx_ab, timeout=5.0)
        ks, kw = raw_request(keep, "GET", "/hive/v0/whoami")
        checks.check("为撤销测试建立并验证新的 keep-alive mTLS 连接", ks == 200)

        checks.section("AC-A8 声明交换 / 验签 / TTL / counter / 三字段分离")
        def rows_synced():
            na = [n for n in state(A)["nodes"] if n["node_id"] == id_b]
            nb = [n for n in state(B)["nodes"] if n["node_id"] == id_a]
            if na and nb:
                a_r, b_r = na[0], nb[0]
                if (a_r.get("signature_valid") is True and b_r.get("signature_valid") is True
                        and a_r.get("identity_verified") is True and b_r.get("identity_verified") is True
                        and a_r.get("trust_status") == "trusted" and b_r.get("trust_status") == "trusted"
                        and a_r.get("statement") and b_r.get("statement")):
                    return a_r, b_r
            return None
        sync_rows = wait_until(rows_synced, timeout=12.0, interval=0.3)
        checks.check("双方经 table/sync 交换签名声明并入表",
                     isinstance(sync_rows, tuple),
                     "" if isinstance(sync_rows, tuple) else "background sync timeout")
        if isinstance(sync_rows, tuple):
            a_row, b_row = sync_rows
            checks.check("节点表三字段分离（signature_valid/identity_verified/trust_status）",
                         a_row["signature_valid"] is True and a_row["identity_verified"] is True
                         and a_row["trust_status"] == "trusted" and b_row["trust_status"] == "trusted")
            checks.check("声明仅以 11 个签名字段参与签名且有外层字段",
                         all(k in b_row["statement"] for k in (
                             "origin_node_id", "boot_id", "counter", "name", "node_status",
                             "key_version", "caps_schema_version", "caps_revision", "caps_digest",
                             "issued_at", "expires_at", "identity_public_key", "signature_alg", "signature"))
                         and b_row["statement"]["signature_alg"] == "ecdsa-p256-sha256")

        # AC-C2：B 以 --caps-revision 2 启动；A 收到更高 revision 声明后自动 mTLS GET /caps 并四项校验。
        def a_caps_view_updated():
            for n in state(A)["nodes"]:
                if (n.get("node_id") == id_b
                        and n.get("caps_revision") == 2
                        and n.get("caps_conflict") is False
                        and n.get("caps_verified_revision") == 2
                        and n.get("caps_verified_digest") == (n.get("statement") or {}).get("caps_digest")):
                    return n
            return None
        caps_row_a = wait_until(a_caps_view_updated, timeout=10.0, interval=0.25)
        checks.check("B 以 --caps-revision 2 启动：A 自动 GET /caps 并四项校验通过（对端 caps 视图 revision=2）",
                     isinstance(caps_row_a, dict),
                     "" if isinstance(caps_row_a, dict) else "等待自动取回/校验超时")
        audit_a_caps = ""
        try:
            audit_a_caps = (dir_a / "audit.log").read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        checks.check("A 审计包含 caps_updated（revision=2）",
                     '"event":"caps_updated"' in audit_a_caps and '"revision":2' in audit_a_caps)

        # 用 A 身份构造各种异常/合法声明，经同一 mTLS 连接发 table/sync 给 B
        a_ident = load_or_create_identity(dir_a, name_override="Alice")
        c_ident = untrusted_ident
        caps_obj = caps_mod.build_caps(1)
        b_state_now = state(B)
        a_row_now = [n for n in b_state_now["nodes"] if n["node_id"] == id_a]
        base_counter = int(a_row_now[0]["statement"]["counter"]) if a_row_now and a_row_now[0].get("statement") else 1
        boot_a = state(A)["self"]["boot_id"]
        now = now_ms()

        def make_astmt(counter: int, name: str, issued: int, expires: int) -> Dict[str, Any]:
            return sign_statement(a_ident, caps_obj, boot_a, "ready", counter, name=name,
                                  issued_at=issued, expires_at=expires)

        valid_a = make_astmt(base_counter, "Alice", now, now + 300_000)
        tampered = copy.deepcopy(valid_a); tampered["name"] = "Tampered"
        expired = make_astmt(base_counter, "ExpiredName", now - 600_000, now - 300_000)
        old_stmt = make_astmt(max(0, base_counter - 1), "OldName", now, now + 300_000)
        bad_alg = copy.deepcopy(valid_a); bad_alg["signature_alg"] = "rsa-pss-sha256"
        fp_bad = copy.deepcopy(valid_a); fp_bad["key_fingerprint"] = "sha256:" + "0" * 64

        def sync_send(statements: List[Dict[str, Any]], since: Optional[Dict[str, int]] = None):
            body = {"since": since or {}, "statements": statements}
            return raw_request(keep, "POST", "/hive/v0/table/sync", body)

        def env(statement: Dict[str, Any], hops: int = 0, source: Optional[str] = None):
            return {
                "statement": statement,
                "relayed_by": id_a,
                "hops": hops,
                "observed_at": now_ms(),
                "source_node_id": source or id_a,
            }

        st_t, obj_t = sync_send([env(tampered)])
        checks.check("table/sync 篡改一字节的声明被拒收（200 但不入表）",
                     st_t == 200 and body_of(obj_t).get("seen", {}).get(id_a, 0) == base_counter)
        st_e, obj_e = sync_send([env(expired)])
        checks.check("table/sync 过期声明被拒收",
                     st_e == 200 and body_of(obj_e).get("seen", {}).get(id_a, 0) == base_counter)
        st_o, obj_o = sync_send([env(old_stmt)])
        checks.check("table/sync 旧 counter 被忽略",
                     st_o == 200 and body_of(obj_o).get("seen", {}).get(id_a, 0) == base_counter)
        st_alg, _ = sync_send([env(bad_alg)])
        st_fp, _ = sync_send([env(fp_bad)])
        checks.check("非白名单 signature_alg 与 fingerprint 不自洽声明被拒收",
                     st_alg == 200 and st_fp == 200
                     and body_of(sync_send([env(tampered)])[1]).get("seen", {}).get(id_a, 0) == base_counter)
        # 未信任节点 C 的合法声明：signature_valid=true / identity_verified=false / trust_status=unknown
        c_stmt = sign_statement(c_ident, caps_obj, c_ident.boot_id, "ready", 1,
                                name="GuestC", issued_at=now_ms(), expires_at=now_ms() + 300_000)
        st_c, _ = sync_send([env(c_stmt, hops=1, source=id_a)])
        def c_row():
            for n in state(B)["nodes"]:
                if n["node_id"] == c_ident.node_id:
                    return n
            return None
        cr = wait_until(c_row, timeout=3.0, interval=0.2)
        checks.check("未知节点声明验签入表但三字段分离（valid=true, verified=false, trust=unknown）",
                     isinstance(cr, dict) and cr.get("signature_valid") is True
                     and cr.get("identity_verified") is False
                     and cr.get("trust_status") == "unknown"
                     and cr.get("source", {}).get("kind") == "relayed")
        # 同 counter 异内容 -> conflict，不选边
        c_conflict = sign_statement(c_ident, caps_obj, c_ident.boot_id, "ready", 1,
                                    name="GuestC-Evil", issued_at=now_ms() + 5, expires_at=now_ms() + 300_005)
        st_cf, _ = sync_send([env(c_conflict, hops=1, source=id_a)])
        time.sleep(0.2)
        cr2 = c_row()
        checks.check("同 counter 异内容标 conflict 且保留原声明",
                     cr2 is not None and cr2.get("conflict") is True
                     and (cr2.get("statement") or {}).get("name") == "GuestC")
        # hops > 2 不接收/不转发
        c_hops = sign_statement(c_ident, caps_obj, c_ident.boot_id, "ready", 2,
                                name="GuestC-Hop3", issued_at=now_ms(), expires_at=now_ms() + 300_000)
        sync_send([env(c_hops, hops=3, source=id_a)])
        time.sleep(0.2)
        cr3 = c_row()
        checks.check("hops 超过 2 的声明被忽略（不接收）",
                     cr3 is not None and (cr3.get("statement") or {}).get("counter") == 1)

        checks.section("AC-A9 撤销：先通知→标 revoked→关旧会话→重建 TLS 表")
        code_rv, res_rv = record_admin(admin_post(admin_b, "/api/trust/revoke", {"node_id": id_a}))
        checks.check("B 撤销 A 返回 revoked 且通知成功",
                     code_rv == 200 and res_rv.get("revoked") is True and res_rv.get("notified") is True,
                     f"{code_rv} {res_rv}")
        # 同一连接上的第二次请求必须失败
        same_conn_failed = False
        try:
            st_after, obj_after = raw_request(keep, "GET", "/hive/v0/ping", timeout=3.0)
            same_conn_failed = not (st_after == 200)
        except Exception:
            same_conn_failed = True
        checks.check("撤销后同一 keep-alive 连接的下一次请求失败", same_conn_failed)
        # 对称清理：A 的信任记录中 B 也变成 revoked
        def both_revoked():
            ta = state(A)["trust"]; tb = state(B)["trust"]
            ra = [t for t in ta if t["node_id"] == id_b]
            rb = [t for t in tb if t["node_id"] == id_a]
            if ra and rb and ra[0]["trust_status"] == "revoked" and rb[0]["trust_status"] == "revoked":
                return ra[0], rb[0]
            return None
        br = wait_until(both_revoked, timeout=5.0, interval=0.2)
        checks.check("撤销后双方 trust_status=revoked 且保留记录/revoked_at",
                     isinstance(br, tuple) and all(x.get("revoked_at") for x in br)
                     and (dir_b / "trust" / f"{id_a}.json").exists())
        audit_b = (dir_b / "audit.log").read_text(encoding="utf-8", errors="replace")
        audit_a = (dir_a / "audit.log").read_text(encoding="utf-8", errors="replace")
        checks.check("B 审计记录 revoke 含 notified=true；A 记录收到撤销",
                     '"event":"revoke"' in audit_b and '"notified":true' in audit_b
                     and "revoke_received" in audit_a)
        # 新连接握手必须失败
        new_handshake_ok = False
        try:
            ctx_old = make_client_ctx(a_cert, a_key, b_cert, verify=True)
            co = raw_connect("127.0.0.1", main_b, ctx_old, timeout=3.0)
            try:
                sto, _ = raw_request(co, "GET", "/hive/v0/whoami")
                new_handshake_ok = (sto == 200)
            except Exception:
                new_handshake_ok = False
            finally:
                co.close()
        except Exception:
            new_handshake_ok = False
        checks.check("撤销后 A 的新 mTLS 连接握手/访问失败", not new_handshake_ok)

        # D1 回归：/revoke 200 的 close 型响应体必须完整（重新配对后用标准 http.client 发送撤销）
        rev_std_ok = False
        rev_std_detail = ""
        try:
            _, res_rp = record_admin(admin_post(admin_b, "/api/pair/open", {}))
            pp_rp = int(res_rp["pair_port"]); code_rp = str(res_rp["code"])
            st_rp, start_rp = record_admin(admin_post(
                admin_a, "/api/pair/start", {"address": f"127.0.0.1:{pp_rp}", "code": code_rp}))
            if st_rp != 200:
                raise RuntimeError(f"re-pair start {st_rp}: {start_rp}")
            pair_id_rp = start_rp["pair_id"]
            admin_post(admin_b, "/api/pair/confirm", {"pair_id": pair_id_rp})
            st_rpa, res_rpa = admin_post(admin_a, "/api/pair/confirm", {"pair_id": pair_id_rp})
            if st_rpa != 200 or res_rpa.get("state") != "trusted":
                raise RuntimeError(f"re-pair confirm {st_rpa}: {res_rpa}")
            ctx_ba_revoke = make_client_ctx(b_cert, b_key, a_cert, verify=True)
            st_rv, raw_rv = stdlib_https_request(
                "127.0.0.1", main_a, ctx_ba_revoke, "POST", "/hive/v0/revoke",
                json.dumps({"target_node_id": id_a}).encode("utf-8"))
            obj_rv = parse_http_body(raw_rv) if raw_rv else None
            body_rv = body_of(obj_rv)
            rev_std_ok = (st_rv == 200 and bool(raw_rv) and isinstance(body_rv, dict)
                          and body_rv.get("ok") is True)
            if not rev_std_ok:
                rev_std_detail = f"status={st_rv} bytes={len(raw_rv or b'')} body={body_rv}"
        except Exception as exc:
            rev_std_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：/revoke 200 关闭型响应体完整（http.client）",
                     rev_std_ok, rev_std_detail)

        checks.section("AC-A5 限额与窗口过期（独立新窗口）")
        # D1 回归：配对端口 pair/begin 200 的 close 型响应体（标准 http.client）
        pb_ok = False
        pb_detail = ""
        try:
            _, res_pb = record_admin(admin_post(admin_b, "/api/pair/open", {}))
            pp_pb = int(res_pb["pair_port"]); code_pb = str(res_pb["code"])
            payload_pb = {
                "code": code_pb,
                "proto": "hive/0.1",
                "node_id": untrusted_ident.node_id,
                "name": "QA-C",
                "identity_public_key": untrusted_ident.identity_public_key,
                "key_fingerprint": untrusted_ident.key_fingerprint,
                "key_version": untrusted_ident.key_version,
                "identity_certificate": untrusted_ident.cert_pem,
                "nonce_a": "11223344556677889900aabbccddeeff",
            }
            stpb, rawpb = stdlib_https_request(
                "127.0.0.1", pp_pb, make_pair_client_ctx(), "POST", "/hive/v0/pair/begin",
                json.dumps(payload_pb, ensure_ascii=False).encode("utf-8"))
            obj_pb = parse_http_body(rawpb) if rawpb else None
            body_pb = body_of(obj_pb)
            pb_ok = (stpb == 200 and bool(rawpb) and isinstance(body_pb, dict)
                     and isinstance(body_pb.get("pair_id"), str)
                     and isinstance(body_pb.get("nonce_b"), str)
                     and len(body_pb.get("nonce_b", "")) == 32)
            if not pb_ok:
                pb_detail = f"status={stpb} bytes={len(rawpb or b'')} body={body_pb}"
        except Exception as exc:
            pb_detail = f"{type(exc).__name__}: {exc}"
        checks.check("D1：配对端口 pair/begin 200 响应体完整（http.client）",
                     pb_ok, pb_detail)
        # 清掉本次 C 的 pending，再开新窗口测错码锁定（不消耗错误次数）
        record_admin(admin_post(admin_b, "/api/pair/close", {}))
        code_o2, res_o2 = record_admin(admin_post(admin_b, "/api/pair/open", {}))
        code2 = str(res_o2.get("code"))
        pp2 = int(res_o2.get("pair_port"))
        wrong = "000000" if code2 != "000000" else "111111"
        wrong_statuses = []
        for _ in range(5):
            try:
                pc = raw_connect("127.0.0.1", pp2, make_pair_client_ctx(), timeout=3.0)
                try:
                    stx, objx = raw_request(pc, "POST", "/hive/v0/pair/begin", {"code": wrong})
                    wrong_statuses.append(stx)
                finally:
                    pc.close()
            except Exception:
                wrong_statuses.append("err")
        # 第 6 次：正确码也应因 5 次错误锁定返回 429
        lock_status = None
        try:
            pc = raw_connect("127.0.0.1", pp2, make_pair_client_ctx(), timeout=3.0)
            try:
                lock_status, lock_obj = raw_request(pc, "POST", "/hive/v0/pair/begin", {"code": code2})
            finally:
                pc.close()
        except Exception:
            lock_status = "err"
        checks.check("错码 5 次后锁定，正确码也返回 429",
                     wrong_statuses and all(x in (400, 403, 429) for x in wrong_statuses)
                     and lock_status == 429)
        record_admin(admin_post(admin_b, "/api/pair/close", {}))
        # 窗口过期自动关闭端口
        code_o3, res_o3 = record_admin(admin_post(admin_b, "/api/pair/open", {"ttl_s": 0.6}))
        pp3 = int(res_o3.get("pair_port"))
        time.sleep(1.4)
        expired_closed = False
        try:
            s = socket.create_connection(("127.0.0.1", pp3), timeout=1.0)
            s.close()
        except OSError:
            expired_closed = True
        checks.check("配对窗口到期后自动关闭端口",
                     state(B)["pairing"]["window_open"] is False and expired_closed)

        checks.section("AC-C3 三实例两跳 gossip / 中继掉线 → relayed unknown")
        # 用高位的独立端口与临时数据目录起 4 个真实进程（A3/B3/C3/D3），D 用于 hops=2。
        tcp_ports: List[int] = []
        while len(tcp_ports) < 8:
            pp = free_tcp_port()
            if pp not in tcp_ports:
                tcp_ports.append(pp)
        a3_main, a3_admin, b3_main, b3_admin, c3_main, c3_admin, d3_main, d3_admin = tcp_ports
        udp_ports: List[int] = []
        while len(udp_ports) < 4:
            up = free_udp_port()
            if up not in udp_ports:
                udp_ports.append(up)
        dir_a3, dir_b3, dir_c3, dir_d3 = (tmp_root / "A3", tmp_root / "B3",
                                           tmp_root / "C3", tmp_root / "D3")
        log_a3 = LOG_DIR / f"integration-{stamp}-A3.log"
        log_b3 = LOG_DIR / f"integration-{stamp}-B3.log"
        log_c3 = LOG_DIR / f"integration-{stamp}-C3.log"
        log_d3 = LOG_DIR / f"integration-{stamp}-D3.log"
        log_paths.extend([log_a3, log_b3, log_c3, log_d3])
        A3 = Instance("Alice3", a3_main, a3_admin, udp_ports[0], dir_a3, log_a3)
        B3 = Instance("Bob3", b3_main, b3_admin, udp_ports[1], dir_b3, log_b3)
        C3 = Instance("Carol3", c3_main, c3_admin, udp_ports[2], dir_c3, log_c3)
        D3 = Instance("Dave3", d3_main, d3_admin, udp_ports[3], dir_d3, log_d3)
        instances.extend([A3, B3, C3, D3])
        for inst in (A3, B3, C3, D3):
            inst.start()
        for inst in (A3, B3, C3, D3):
            inst.wait_ready()
        id_a3 = state(A3)["self"]["node_id"]
        id_b3 = state(B3)["self"]["node_id"]
        id_c3 = state(C3)["self"]["node_id"]
        id_d3 = state(D3)["self"]["node_id"]

        pair_bc_ok, pair_bc_msg = pair_instances(B3, C3)
        pair_ba_ok, pair_ba_msg = pair_instances(B3, A3)
        pair_cd_ok, pair_cd_msg = pair_instances(C3, D3)
        checks.check("三实例两跳拓扑配对成功：B↔C、B↔A、C↔D（A 不配 C/D）",
                     pair_bc_ok and pair_ba_ok and pair_cd_ok,
                     f"bc={pair_bc_ok}:{pair_bc_msg} ba={pair_ba_ok}:{pair_ba_msg} cd={pair_cd_ok}:{pair_cd_msg}")

        def _node_row(inst: Instance, node_id: str) -> Optional[Dict[str, Any]]:
            try:
                for row in state(inst).get("nodes", []):
                    if row.get("node_id") == node_id:
                        return row
            except Exception:
                return None
            return None

        def _c_relayed_on_a3():
            row = _node_row(A3, id_c3)
            if not isinstance(row, dict):
                return None
            src = row.get("source") or {}
            via = src.get("via") or []
            if (src.get("kind") == "relayed" and id_b3 in via and src.get("hops") == 1
                    and row.get("signature_valid") is True
                    and row.get("identity_verified") is False
                    and row.get("trust_status") == "unknown"
                    and row.get("link_status") == "unknown"):
                return row
            return None
        c_relayed = wait_until(_c_relayed_on_a3, timeout=18.0, interval=0.25)
        checks.check("三实例两跳：A 的 C 行 source.kind=relayed / via 含 B / hops=1 / 验签有效 / 身份未验证 / trust unknown",
                     isinstance(c_relayed, dict),
                     "" if isinstance(c_relayed, dict) else "等待 C 声明经 B 到 A 超时")

        def _d_relayed_on_a3():
            row = _node_row(A3, id_d3)
            if not isinstance(row, dict):
                return None
            src = row.get("source") or {}
            via = src.get("via") or []
            if (src.get("kind") == "relayed" and id_b3 in via and src.get("hops") == 2
                    and row.get("signature_valid") is True
                    and row.get("identity_verified") is False
                    and row.get("trust_status") == "unknown"):
                return row
            return None
        d_relayed = wait_until(_d_relayed_on_a3, timeout=22.0, interval=0.25)
        checks.check("三实例两跳：D 行经 C→B→A 到达（hops=2、relayed via B、三字段分离）",
                     isinstance(d_relayed, dict),
                     "" if isinstance(d_relayed, dict) else "等待 D 声明两跳传播超时")

        trust_a3_ids = {t.get("node_id") for t in state(A3).get("trust", [])}
        checks.check("A 只信任 B，未因转告信任 C/D（信任不传播）",
                     id_b3 in trust_a3_ids and id_c3 not in trust_a3_ids and id_d3 not in trust_a3_ids)

        can_reach_c3 = False
        try:
            ctx_a3c3 = make_client_ctx(dir_a3 / "identity_cert.pem", dir_a3 / "identity_key.pem",
                                       dir_c3 / "identity_cert.pem", verify=False)
            cu = raw_connect("127.0.0.1", c3_main, ctx_a3c3, timeout=2.5)
            try:
                stu, _ = raw_request(cu, "GET", "/hive/v0/whoami", timeout=2.0)
                can_reach_c3 = (stu == 200)
            except Exception:
                can_reach_c3 = False
            finally:
                cu.close()
        except Exception:
            can_reach_c3 = False
        trust_c3_ids = {t.get("node_id") for t in state(C3).get("trust", [])}
        checks.check("A 不会因两跳声明信任/连上 C：握手/访问被拒，C 信任表也无 A",
                     (not can_reach_c3) and id_a3 not in trust_c3_ids)

        tri_state_dumps = [state(A3), state(B3), state(C3), state(D3)]
        response_dump.extend(tri_state_dumps)

        # Windows 上 Popen.terminate() 是硬终止、不是优雅停服；这里用 B3 的真实身份向 A3 发送
        # 与 stop_network() 相同的 /hive/v0/bye，再终止 B3 进程；stop_network 发 bye 由 BYE-1 单测覆盖。
        bye_ok = False
        try:
            ctx_b3a3 = make_client_ctx(dir_b3 / "identity_cert.pem", dir_b3 / "identity_key.pem",
                                       dir_a3 / "identity_cert.pem", verify=True)
            cb = raw_connect("127.0.0.1", a3_main, ctx_b3a3, timeout=4.0)
            try:
                stb, ob = raw_request(cb, "POST", "/hive/v0/bye", {"reason": "shutdown"}, timeout=3.0)
                bye_ok = (stb == 200 and (body_of(ob) or {}).get("ok") is True)
            finally:
                cb.close()
        except Exception:
            bye_ok = False
        checks.check("B 停服前发出已认证 /bye（A 接受）", bye_ok)
        bye_sent_at = time.monotonic()

        # D1 回归（QA 第 1 轮复现）：bye 后保护窗内，B 的迟到已认证请求不得把 A 上的 B/C/D 行翻回 up。
        late_ok = False
        late_detail = ""
        try:
            c_row_now = _node_row(A3, id_c3) or {}
            c_stmt_old = c_row_now.get("statement") or {}
            c_ident = load_or_create_identity(dir_c3)
            now_late = now_ms()
            c_stmt_late = sign_statement(
                c_ident, caps_mod.build_caps(1), c_ident.boot_id, "ready",
                int(c_stmt_old.get("counter") or 0) + 1, name="Carol3",
                issued_at=now_late, expires_at=now_late + 300_000)
            ctx_late = make_client_ctx(dir_b3 / "identity_cert.pem", dir_b3 / "identity_key.pem",
                                       dir_a3 / "identity_cert.pem", verify=True)
            lc = raw_connect("127.0.0.1", a3_main, ctx_late, timeout=4.0)
            try:
                st_lw, _ = raw_request(lc, "GET", "/hive/v0/whoami", timeout=3.0)
                st_ls, _ = raw_request(
                    lc, "POST", "/hive/v0/table/sync",
                    {"since": {}, "statements": [{
                        "statement": c_stmt_late, "relayed_by": id_b3, "hops": 1,
                        "observed_at": now_late, "source_node_id": id_b3}]},
                    timeout=3.0)
            finally:
                lc.close()
            time.sleep(0.1)
            rb_late = _node_row(A3, id_b3) or {}
            rc_late = _node_row(A3, id_c3) or {}
            rd_late = _node_row(A3, id_d3) or {}
            late_ok = (st_lw == 200 and st_ls == 200
                       and rb_late.get("link_status") == "down"
                       and rb_late.get("session_status") == "closed"
                       and rc_late.get("node_status") == "unknown"
                       and rc_late.get("link_status") == "unknown"
                       and rd_late.get("node_status") == "unknown")
            if not late_ok:
                late_detail = (f"whoami={st_lw} sync={st_ls} "
                               f"B={rb_late.get('link_status')}/{rb_late.get('session_status')} "
                               f"C={rc_late.get('node_status')}/{rc_late.get('link_status')} "
                               f"D={rd_late.get('node_status')}/{rd_late.get('link_status')}")
        except Exception as exc:
            late_detail = f"{type(exc).__name__}: {exc}"
        checks.check("bye 保护窗内迟到 whoami/table/sync（含新中继声明）不把 B/C/D 翻回 up",
                     late_ok, late_detail)

        c_pre_stop = _node_row(A3, id_c3) or {}
        c_acc_pre_stop = c_pre_stop.get("accepted_counter")
        c_stmt_counter_pre_stop = (c_pre_stop.get("statement") or {}).get("counter")
        b_pre_stop = _node_row(A3, id_b3) or {}
        b_last_auth_pre_stop = b_pre_stop.get("last_auth_ms")
        stop_started = time.monotonic()
        B3.stop()
        def _relays_unknown_after_b_stop():
            rc = _node_row(A3, id_c3)
            rd = _node_row(A3, id_d3)
            rb = _node_row(A3, id_b3)
            if not (isinstance(rc, dict) and isinstance(rd, dict) and isinstance(rb, dict)):
                return None
            if (rc.get("node_status") == "unknown" and rc.get("link_status") == "unknown"
                    and rd.get("node_status") == "unknown" and rd.get("link_status") == "unknown"
                    and rb.get("link_status") == "down"):
                return True
            return None
        relays_down = wait_until(_relays_unknown_after_b_stop, timeout=5.0, interval=0.2)
        elapsed_down = time.monotonic() - stop_started
        checks.check("停 B 后 ≤5 秒：A 上经 B 看的 C/D 行 node_status=unknown、link_status=unknown，B 行 down",
                     bool(relays_down), f"elapsed={elapsed_down:.2f}s")

        checks.section("AC-W2 中继恢复重算：B 回流已认证流量后 C 行立即恢复 ready（不换声明）")
        # 先等 bye 保护窗真正过去（≥5.5 秒），再同数据目录/同端口重启 B。
        if bye_sent_at is not None:
            wait_bye = 5.6 - (time.monotonic() - bye_sent_at)
            if wait_bye > 0:
                time.sleep(wait_bye)
        restart_ok = False
        restart_detail = ""
        for attempt in range(1, 4):
            try:
                B3.log_path = LOG_DIR / f"integration-{stamp}-B3-restart{attempt}.log"
                log_paths.append(B3.log_path)
                B3.start()
                B3.wait_ready(timeout=12.0)
                restart_ok = True
                break
            except Exception as exc:
                restart_detail = f"attempt={attempt} {type(exc).__name__}: {exc}"
                try:
                    B3.stop()
                except Exception:
                    pass
                time.sleep(0.6)
        checks.check("中继恢复重算：B 停服后同数据目录/同端口重启成功（节点 ID 不变）",
                     restart_ok and state(B3)["self"]["node_id"] == id_b3,
                     restart_detail if not restart_ok else "")
        if restart_ok:
            # 计时起点：B 重启后 A 上 B 行出现第一条已认证流量（last_auth_ms 前进）。
            t_restart_ready = time.monotonic()
            t_first_traffic = None
            first_deadline = t_restart_ready + 12.0
            while time.monotonic() < first_deadline:
                rb_now = _node_row(A3, id_b3) or {}
                last_auth_now = rb_now.get("last_auth_ms")
                if (rb_now.get("link_status") == "up"
                        and isinstance(last_auth_now, int) and not isinstance(last_auth_now, bool)
                        and (not isinstance(b_last_auth_pre_stop, int)
                             or last_auth_now > b_last_auth_pre_stop)):
                    t_first_traffic = time.monotonic()
                    break
                time.sleep(0.05)
            c_restored = None
            if t_first_traffic is not None:
                c_restored = wait_until(
                    lambda: ((_node_row(A3, id_c3) or {}).get("node_status") == "ready"
                             and (_node_row(A3, id_c3) or {}).get("link_status") == "unknown"),
                    timeout=5.0, interval=0.05)
            t_restored = time.monotonic()
            elapsed_from_traffic = (t_restored - t_first_traffic) if t_first_traffic is not None else None
            elapsed_from_ready = t_restored - t_restart_ready
            c_after = _node_row(A3, id_c3) or {}
            acc_after = c_after.get("accepted_counter")
            stmt_counter_after = (c_after.get("statement") or {}).get("counter")
            checks.check("中继恢复重算：B 重启后第一条已认证流量起 ≤5 秒 A 上 C 行恢复 node_status=ready",
                         bool(c_restored) and elapsed_from_traffic is not None
                         and elapsed_from_traffic <= 5.0,
                         f"first_traffic_wait={(t_first_traffic - t_restart_ready) if t_first_traffic else -1:.2f}s "
                         f"from_traffic={elapsed_from_traffic if elapsed_from_traffic is not None else -1:.2f}s "
                         f"from_ready={elapsed_from_ready:.2f}s "
                         f"row={c_after.get('node_status')}/{c_after.get('link_status')} "
                         f"src={(c_after.get('source') or {})} "
                         f"stmt_status={((c_after.get('statement') or {}).get('node_status'))} "
                         f"local_expiry={c_after.get('local_expiry')} now={now_ms()} "
                         f"B={(_node_row(A3, id_b3) or {}).get('link_status')}/"
                         f"{(_node_row(A3, id_b3) or {}).get('last_auth_ms')} "
                         f"B_prev_auth={b_last_auth_pre_stop}")
            checks.check("中继恢复重算：C 行 counters 不变（非靠 C 新声明）",
                         acc_after == c_acc_pre_stop and stmt_counter_after == c_stmt_counter_pre_stop,
                         f"accepted={c_acc_pre_stop}->{acc_after} stmt={c_stmt_counter_pre_stop}->{stmt_counter_after}")

        checks.section("AC-A1 私钥不泄露扫描")
        # 汇总关键响应用于扫描
        response_dump.extend([st_a, st_b, state(A), state(B)])
        dump_text = json.dumps(response_dump, ensure_ascii=False, default=str)
        log_text = ""
        for lp in log_paths:
            if lp.exists():
                log_text += lp.read_text(encoding="utf-8", errors="replace")
        ok_leak, detail_leak = scan_private_key_leaks(
            [dir_a, dir_b, dir_c, dir_a3, dir_b3, dir_c3, dir_d3], dump_text, log_text)
        checks.check("私钥不出现在响应/日志/identity.json/广播数据落盘文件", ok_leak, detail_leak)

    except Exception as exc:
        checks.check("集成测试未发生未捕获异常", False, f"{type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
    finally:
        for conn in (keep, keep2):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        for inst in instances:
            try:
                inst.stop()
            except Exception:
                pass
        # 给端口释放一点时间
        time.sleep(0.3)
        keep_tmp = os.environ.get("HIVE_KEEP_TMP") == "1"
        if not keep_tmp:
            shutil.rmtree(tmp_root, ignore_errors=True)
        else:
            print(f"[hive] 按 HIVE_KEEP_TMP=1 保留临时目录: {tmp_root}")

    print(f"\n合计 {checks.passed + checks.failed} 项，失败 {checks.failed} 项", flush=True)
    for f in checks.failures:
        print("  FAIL:", f, flush=True)
    print(f"INTEGRATION PASS={checks.passed} FAIL={checks.failed}", flush=True)
    return 0 if checks.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())