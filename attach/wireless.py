#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""无线蜂群版手机麦克风 / 摄像头 / 提示屏（同一 Wi-Fi · mTLS /hive/v0/ops）。

链路：电脑 ── 蜂群 mTLS（TLS 1.3 双向 + SPKI 固定）── 手机目-MU 2.13+
  mic.chunk       每次 0.96 s、16 kHz 单声道 s16le PCM（30720 B；960 ms = 15 × 64 ms，
                  与 MU LiveAudioSource 1024 样本/块对齐，避免 400 ms 的 448 ms 量化丢帧）
  camera.snapshot 每次一张 JPEG（手机 MU 当前所选摄像头）
  screen.show     向手机前台「提示屏」页面发一句话大字显示（不发声/不震动/不改亮度；无线专属）

线程模型（HiveClient 一连接一 socket，不能跨线程并发）：
  - mic 泵线程独占 _mic_cli（timeout 4.0），单泵写入 10 秒环形缓冲；每个
    /api/attach/mic.pcm 连接只拿一个读游标（create_mic_cursor/iter_mic），从最近
    ≤1 秒缓冲起读（首字节不等整块，3 s/5 s 平均速率达标）。
  - camera 独占 _cam_cli（timeout 6.0，单次请求超时 5.0），用 _cam_lock 串行；
    遇到连接级失败（unavailable/连接关闭/被拒/超时）时关掉旧 _cam_cli → 立刻重连
    一次并重试 snapshot（W2-1）；403/429/503 等业务错误不重试。
  - screen.show 每次用一次性短连接（timeout 5.0，单次请求 3.0）+ 独立 _screen_lock，
    只走无线蜂群；连接级失败只重连重试一次，403/429/503 等业务错误不重试。
  - connect 的 ping 探测用短连接；disconnect 只关 socket/停线程，绝不发 bye。
"""
from __future__ import annotations

import atexit
import json
import os
import re
import socket
import ssl
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from hive.ops import status_to_code
from hive.wire import HiveError, now_ms

ROOT = Path(__file__).resolve().parent.parent
OPS_PATH = "/hive/v0/ops"
DEFAULT_PEER_PORT = 8950
DEFAULT_HIVE_ADMIN_URL = "http://127.0.0.1:8941"
_DISCOVERY_UNSET = object()

# 16 kHz 单声道 16-bit LE = 32000 字节/秒
BYTES_PER_SEC = 16000 * 2
# 960 ms = 15 × 64 ms：MU LiveAudioSource 每次 AudioRecord.read 读 1024 样本（64 ms），
# 400 ms 需 7 块（448 ms）并丢掉最后一块的 768 样本 → 实测仅标称 ~88%；
# 960 ms 恰好 15 块、无余数丢弃（且 <= MU 上限 1000 ms）。
MIC_CHUNK_MS = 960
RING_SECONDS = 10.0
RING_BYTES = int(RING_SECONDS * BYTES_PER_SEC)        # 320000
MAX_MIC_CHUNK = 6400                                  # 单次最多吐 200 ms
# 新连接从最近至多 1 秒的已收缓冲起读（只取最近 ≤1 秒，不吐几秒前旧声音）；
# 出错恢复时用 _mic_stale_before 跳过出错前数据。
MIC_PREFETCH_BYTES = 32000

CONTROL_TIMEOUT = 3.0
MIC_TIMEOUT = 4.0                                     # 960 ms 采集 + MU 最多再等 800 ms
CAMERA_TIMEOUT = 6.0
CAMERA_REQUEST_TIMEOUT = 5.0
SCREEN_TIMEOUT = 5.0
SCREEN_REQUEST_TIMEOUT = 3.0
FIRST_CHUNK_WAIT = 2.0
MIC_BACKOFFS = (0.5, 1.0, 2.0, 5.0)
MIC_FORBIDDEN_BACKOFF = 10.0                          # HTTP 403 降频：只授权 screen.show 时避免每秒刷审计

UNREACHABLE_MSG = "手机不在线或蜂群没开（要同一 Wi\u2011Fi 且两边蜂群都开着）"
LINK_LOST_MSG = "和手机的连接断了，正在重连…"
MIC_UNAVAILABLE_MSG = "手机麦克风暂时不可用，正在重试…"
CAMERA_UNAVAILABLE_MSG = "手机摄像头暂时不可用，请稍后再试"
NO_IDENTITY_MSG = "还没开过蜂群（找不到电脑的蜂群身份），请先双击『启动蜂群.bat』"
NO_TRUST_MSG = "手机不在信任列表里：先启动电脑蜂群（启动蜂群.bat）并完成配对"

SCREEN_NOT_CONNECTED_MSG = "手机未接入（无线）"
SCREEN_FORBIDDEN_MSG = "手机还没授权「提示屏」：到手机 MU 的 蜂群网络 → 信任列表 → 授权 里把「手机提示屏（screen.show）」打开"
SCREEN_NOT_OPEN_MSG = "手机还没打开提示屏页面：先在手机 MU 首页点「提示屏」（保持亮屏，不要切到别的应用）"
SCREEN_RATE_MSG = "发得太快了：手机每分钟最多受理 30 条提示，请稍后再试"
SCREEN_BAD_REQUEST_MSG = "手机说提示内容不合规：请检查是不是 1–200 个字、时长是不是 1–600 秒"
SCREEN_TIMEOUT_MSG = "连不上手机：请检查手机和电脑是否连着同一个 Wi‑Fi、手机 MU 的「蜂群网络」是否开着，再试一次"
SCREEN_REJECTED_CONN_MSG = "手机拒绝了连接（证书或信任记录不符，请重新配对）"
SCREEN_BAD_REPLY_MSG = "手机回的话看不懂（可能 MU 版本太旧），请确认手机已装 MU 2.14"


class WirelessError(RuntimeError):
    """无线接入的中文错误。"""


class MicCursor:
    """一个 /api/attach/mic.pcm 客户端在无线环形缓冲里的读游标。"""

    __slots__ = ("cid", "pos", "skipped_bytes", "skipped_chunks",
                 "created_at", "stop_event")

    def __init__(self, cid: int, pos: int, stop_event: threading.Event):
        self.cid = cid
        self.pos = pos
        self.skipped_bytes = 0
        self.skipped_chunks = 0
        self.created_at = time.time()
        self.stop_event = stop_event


def _as_port(value: Any, default: Optional[int] = None) -> Optional[int]:
    if isinstance(value, bool):
        return default
    try:
        n = int(value)
    except Exception:
        return default
    if 1 <= n <= 65535:
        return n
    return default


def _split_host_port(text: Any, default_port: int) -> Tuple[str, int]:
    """解析 'host:port' / 'host'（缺失端口用 default_port）。"""
    s = str(text or "").strip()
    if not s:
        return "", int(default_port)
    if s.startswith("["):
        if "]:" in s:
            host, port_s = s[1:].split("]:", 1)
            p = _as_port(port_s, default_port)
            return host, int(p if p is not None else default_port)
        return s.strip("[]"), int(default_port)
    if s.count(":") == 1:
        host, port_s = s.rsplit(":", 1)
        p = _as_port(port_s, None)
        if host and p is not None:
            return host, int(p)
    return s, int(default_port)


def _candidate_endpoints(rec: Dict[str, Any], row: Optional[Dict[str, Any]]) -> List[Tuple[str, int]]:
    """按 M1 顺序给一个已信任节点生成去重后的候选端点。

    ① trust peer_address:peer_port → ② nodes addrs → ③ last_remote_addr:peer_port
    → ④ last_remote_addr:8950（缺省）。
    """
    rec = rec if isinstance(rec, dict) else {}
    row = row if isinstance(row, dict) else {}
    peer_port = _as_port(rec.get("peer_port"), DEFAULT_PEER_PORT)
    assert peer_port is not None
    out: List[Tuple[str, int]] = []
    seen = set()

    def add(host: Any, port: Any) -> None:
        h = str(host or "").strip()
        p = _as_port(port, DEFAULT_PEER_PORT)
        if not h or p is None:
            return
        key = (h, int(p))
        if key in seen:
            return
        seen.add(key)
        out.append(key)

    # ① 信任记录 peer_address:peer_port
    pa = rec.get("peer_address")
    if isinstance(pa, str) and pa.strip():
        h, p = _split_host_port(pa, int(peer_port))
        add(h, p)

    # ② 节点表 addrs
    addrs = row.get("addrs")
    if isinstance(addrs, list):
        for item in addrs:
            if isinstance(item, str) and item.strip():
                h, p = _split_host_port(item, int(peer_port))
                add(h, p)
            elif isinstance(item, dict):
                h = item.get("host") or item.get("address") or item.get("ip")
                p = item.get("port", peer_port)
                if h:
                    add(h, p)

    # ③ last_remote_addr:peer_port → ④ 缺省 :8950
    lra = row.get("last_remote_addr")
    if isinstance(lra, str) and lra.strip():
        h, p = _split_host_port(lra, int(peer_port))
        add(h, p)
        add(h, DEFAULT_PEER_PORT)

    return out


def _trust_endpoint(rec: Dict[str, Any]) -> Tuple[str, int]:
    """信任记录里当前保存的 (host, port)。"""
    rec = rec if isinstance(rec, dict) else {}
    peer_port = _as_port(rec.get("peer_port"), DEFAULT_PEER_PORT) or DEFAULT_PEER_PORT
    pa = rec.get("peer_address")
    if isinstance(pa, str) and pa.strip():
        host, port = _split_host_port(pa, int(peer_port))
        if host:
            return host, int(port)
    return "", int(peer_port)


def _merge_endpoint_candidates(discovered: List[Tuple[str, int]],
                               base: List[Tuple[str, int]]) -> List[Tuple[str, int]]:
    """发现地址优先 + 原候选，按 (host, port) 去重保序。"""
    out: List[Tuple[str, int]] = []
    seen = set()
    for host, port in list(discovered or []) + list(base or []):
        h = str(host or "").strip()
        p = _as_port(port, DEFAULT_PEER_PORT)
        if not h or p is None:
            continue
        key = (h, int(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _normalize_discovery_rows(rows: Any, node_id: str = "") -> List[Tuple[str, int]]:
    """把发现源的各种形状归一成 [(host, port)]（按 (host, port) 去重）。

    支持的形状：
      - [{node_id, address, port}, ...]（hive.discovery / 管理页 /api/state）
      - {node_id: {address, port}} 或 {node_id: "host:port"}
      - [("host", port), ...] / ["host:port", ...]
    """
    out: List[Tuple[str, int]] = []
    seen = set()

    def add(host: Any, port: Any = None) -> None:
        h = str(host or "").strip()
        if not h or any(ch.isspace() for ch in h) or "/" in h or "\\" in h:
            return
        p = _as_port(port, DEFAULT_PEER_PORT)
        if p is None:
            return
        key = (h, int(p))
        if key in seen:
            return
        seen.add(key)
        out.append(key)

    def add_one(row: Any) -> None:
        if isinstance(row, str):
            h, p = _split_host_port(row, DEFAULT_PEER_PORT)
            add(h, p)
            return
        if isinstance(row, (tuple, list)):
            if not row:
                return
            add(row[0], row[1] if len(row) > 1 else DEFAULT_PEER_PORT)
            return
        if not isinstance(row, dict):
            return
        rid = row.get("node_id") or row.get("peer_node_id") or row.get("id")
        if rid and node_id and str(rid) != node_id:
            return
        host = row.get("address") or row.get("host") or row.get("ip")
        if not host and isinstance(row.get("addr"), str):
            h, p = _split_host_port(row.get("addr"), row.get("port", DEFAULT_PEER_PORT))
            add(h, p)
            return
        add(host, row.get("port", DEFAULT_PEER_PORT))

    if isinstance(rows, dict):
        if node_id and node_id in rows:
            add_one(rows[node_id])
        elif any(k in rows for k in ("address", "host", "ip", "addr", "port", "node_id", "id")):
            add_one(rows)
        else:
            for rid, row in rows.items():
                if node_id and str(rid) != node_id:
                    continue
                add_one(row)
    elif isinstance(rows, (list, tuple)):
        for row in rows:
            add_one(row)
    elif rows is not None:
        add_one(rows)
    return out


def _discovery_candidates(discovery: Any, node_id: str) -> List[Tuple[str, int]]:
    """从发现源取该节点的候选端点；空/异常一律返回 []，不阻断原连接逻辑。"""
    if discovery is None:
        return []
    try:
        if hasattr(discovery, "get_discovered"):
            rows = discovery.get_discovered()
        elif hasattr(discovery, "discovered"):
            attr = discovery.discovered
            rows = attr() if callable(attr) else attr
        elif callable(discovery):
            try:
                rows = discovery(node_id)
            except TypeError:
                rows = discovery()
        else:
            rows = discovery
    except Exception:
        return []
    return _normalize_discovery_rows(rows, node_id)


def _write_trust_endpoint(hive_dir: Path, node_id: str,
                          host: str, port: int) -> bool:
    """把探测成功的端点写回 trust/<node>.json，保留其它字段。

    只改 peer_address / peer_port（旧记录若另有 host/port 也同步）与 updated_at；
    未变化、文件不存在或写失败时返回 False。
    """
    h = str(host or "").strip()
    p = _as_port(port, None)
    if not node_id or not h or p is None:
        return False
    if "/" in node_id or "\\" in node_id or ".." in node_id:
        return False
    path = Path(hive_dir) / "trust" / f"{node_id}.json"
    try:
        rec = json.loads(path.read_bytes().decode("utf-8-sig"))
    except Exception:
        return False
    if not isinstance(rec, dict):
        return False
    old_host, old_port = _trust_endpoint(rec)
    if (old_host == h and int(old_port) == int(p)
            and rec.get("peer_address") == h
            and _as_port(rec.get("peer_port"), None) == int(p)):
        return False
    rec["peer_address"] = h
    rec["peer_port"] = int(p)
    if "host" in rec:
        rec["host"] = h
    if "port" in rec:
        rec["port"] = int(p)
    rec["updated_at"] = now_ms()
    try:
        from hive.store import atomic_write_json
        atomic_write_json(path, rec)
    except Exception:
        return False
    return True


class _HiveAdminDiscovery:
    """默认发现源：只读本机蜂群管理页 /api/state 的 discovered（短超时）。

    蜂群进程没开/接口异常时返回 []，连接自然回到原 trust/nodes 候选逻辑。
    """

    def __init__(self, base_url: str = "", timeout: float = 0.35):
        env_url = (os.environ.get("ASSISTANT_HIVE_ADMIN_URL") or "").strip()
        self.base_url = str(base_url or env_url or DEFAULT_HIVE_ADMIN_URL).rstrip("/")
        self.timeout = float(timeout)

    def get_discovered(self) -> List[Dict[str, Any]]:
        if not self.base_url:
            return []
        try:
            import urllib.request
            req = urllib.request.Request(self.base_url + "/api/state", method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(262144)
            obj = json.loads(raw.decode("utf-8-sig", "replace"))
        except Exception:
            return []
        rows = obj.get("discovered") if isinstance(obj, dict) else None
        if not isinstance(rows, list):
            return []
        return [dict(r) for r in rows if isinstance(r, dict)]


def _decode_error_body(raw: Any) -> Tuple[str, str]:
    """从 /hive/v0/ops 错误响应里取 (code, message)；非 JSON 返回空串。"""
    if not raw:
        return "", ""
    try:
        obj = json.loads(bytes(raw).decode("utf-8"))
    except Exception:
        return "", ""
    if not isinstance(obj, dict):
        return "", ""
    err = obj.get("error")
    if not isinstance(err, dict):
        body = obj.get("body")
        if isinstance(body, dict):
            err = body.get("error")
    if not isinstance(err, dict):
        return "", ""
    code = err.get("code") if isinstance(err.get("code"), str) else ""
    msg = err.get("message") if isinstance(err.get("message"), str) else ""
    return code, msg.strip()


# 任何用户可见 error 字段都不得出现英文异常类名（如 ConnectionRefusedError / SecurityException）。
_EXC_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)\b")


def _has_exception_name(text: Any) -> bool:
    return bool(_EXC_NAME_RE.search(str(text or "")))


def _is_transport_exception(exc: BaseException) -> bool:
    """连接被拒/超时/中断/SSL/EOF 等底层传输异常。"""
    return isinstance(exc, (ConnectionError, TimeoutError, socket.timeout,
                            ssl.SSLError, EOFError, OSError))


def _safe_error_text(text: Any, fallback: str) -> str:
    s = str(text or "").strip()
    if not s or _has_exception_name(s):
        return fallback
    return s


def _map_http_error(status: int, raw: Any, op: str) -> Tuple[str, str]:
    """HTTP 非 200 → (中文消息, 分类)。分类: forbidden/rate_limited/unavailable/unauthorized/other。"""
    body_code, body_msg = _decode_error_body(raw)
    code = body_code or status_to_code(status)
    if status == 403 or code == "forbidden":
        return (f"手机未授权：{op}——请到手机 蜂群网络 → 信任列表 → 授权 里打开",
                "forbidden")
    if status == 429 or code == "rate_limited":
        return "手机说太快了（限速），请稍后再试", "rate_limited"
    if status == 503:
        return (_safe_error_text(
            body_msg, "手机暂时无法提供（可能没权限、被占用或后台受限），请稍后再试"),
            "unavailable")
    if status == 401:
        return "手机连接已过期，正在重新连接（请稍后再试）", "unauthorized"
    if body_msg:
        msg = _safe_error_text(body_msg, "")
        if msg:
            return f"手机返回错误（HTTP {status}）：{msg}", "other"
    return f"手机返回错误（HTTP {status}）", "other"


def _probe_error_text(exc: Exception) -> str:
    """connect 逐地址探测的失败说明：全中文，不带英文异常类名。"""
    if isinstance(exc, HiveError):
        if exc.code in ("forbidden", "unauthorized"):
            return "手机拒绝了连接（证书/信任记录不符）"
        if exc.code in ("unavailable", "unreachable"):
            return "连接失败（手机不在线或蜂群没开）"
        msg = _safe_error_text(exc.message, "")
        return msg[:120] if msg else "连接失败"
    if _is_transport_exception(exc):
        return "连接失败（手机不在线或蜂群没开）"
    return "连接失败"


def _default_client_factory(identity: Any, trust_record: Dict[str, Any],
                            host: str, port: int, timeout: float) -> Any:
    from hive.client import HiveClient
    return HiveClient(identity, trust_record, host, port, timeout=timeout)


def resolve_hive_dir(root: Optional[Any] = None) -> Path:
    """蜂群数据目录规则（M2，只读判定）：

    ① ASSISTANT_HIVE_DATA_DIR（绝对或相对项目根）且含 identity.json → 用它；
    ② data/hive/trust 空且 hive_data/trust 非空且 hive_data/identity.json 存在 → hive_data；
    ③ 否则：已有 identity 的 data/hive / hive_data 只读命中；都没有才回退 resolve_data_dir()。
    """
    base = Path(root or ROOT).resolve()
    env = (os.environ.get("ASSISTANT_HIVE_DATA_DIR") or "").strip().strip('"')
    if env:
        p = Path(env)
        if not p.is_absolute():
            p = base / p
        try:
            if (p / "identity.json").is_file():
                return p
        except OSError:
            pass

    data_hive = base / "data" / "hive"
    hive_data = base / "hive_data"

    def _trust_count(directory: Path) -> int:
        try:
            return sum(1 for _ in (directory / "trust").glob("*.json"))
        except OSError:
            return 0

    if (_trust_count(data_hive) == 0 and _trust_count(hive_data) > 0
            and (hive_data / "identity.json").is_file()):
        return hive_data
    if (data_hive / "identity.json").is_file():
        return data_hive
    if (hive_data / "identity.json").is_file():
        return hive_data
    try:
        from hive.store import resolve_data_dir
        return Path(resolve_data_dir(base))
    except Exception:
        return data_hive


class WirelessManager:
    """无线手机麦克风/摄像头管理器（进程内每个 WebUI 一个实例）。"""

    def __init__(self, hive_dir: Optional[Any] = None, root: Optional[Any] = None,
                 client_factory: Optional[Callable[..., Any]] = None,
                 discovery: Any = _DISCOVERY_UNSET):
        self._root = Path(root or ROOT).resolve()
        self._hive_dir = Path(hive_dir).resolve() if hive_dir else resolve_hive_dir(self._root)
        self._client_factory = client_factory or _default_client_factory
        # 发现源：显式传入（测试用假对象）优先；生产默认读蜂群管理页发现列表；
        # 显式传了 hive_dir（离线测试/临时目录）时默认不联网。
        if discovery is _DISCOVERY_UNSET:
            self._discovery = _HiveAdminDiscovery() if hive_dir is None else None
        else:
            self._discovery = discovery
        self._op_lock = threading.RLock()
        self._lock = threading.RLock()
        self._cam_lock = threading.Lock()
        self._screen_lock = threading.Lock()

        self._identity: Any = None
        self._identity_sig: Any = None
        self._pc_node_id = self._read_identity_node_id()
        self._peers_cache: Optional[Dict[str, Any]] = None
        self._peers_cache_sig: Any = None

        self._connected = False
        self._node_id = ""
        self._name = ""
        self._host = ""
        self._port = 0
        self._error = ""
        self._mic_ok = False
        self._camera_ok = False
        self._mic_error = ""
        self._camera_error = ""
        self._last_mic_bytes = 0
        self._last_camera_at = 0.0
        self._last_mic_at = 0.0
        self._mic_stale_before = 0          # 出错前的缓冲位置；恢复后新游标从这里起读

        # 麦克风环形缓冲（写位置用 _mic_total 绝对计数）
        self._mic_ring = bytearray(RING_BYTES)
        self._mic_total = 0
        self._mic_cursors: Dict[int, MicCursor] = {}
        self._next_cursor_id = 1

        self._conn_stop: Optional[threading.Event] = None
        self._mic_thread: Optional[threading.Thread] = None
        self._mic_first_evt: Optional[threading.Event] = None
        self._mic_cli: Any = None
        self._cam_cli: Any = None
        self._cam_identity: Any = None          # 重连 camera 用（connect 时记下）
        self._cam_rec: Dict[str, Any] = {}
        self._last_probe_results: List[Dict[str, Any]] = []
        self._retry_in_s = 0.0

        atexit.register(self.stop)

    # ------------------------------------------------------------------
    # 身份 / 快照
    # ------------------------------------------------------------------
    def _read_identity_node_id(self) -> str:
        p = self._hive_dir / "identity.json"
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return ""
        if isinstance(obj, dict) and isinstance(obj.get("node_id"), str):
            return obj["node_id"]
        return ""

    def _has_identity_files(self) -> bool:
        return ((self._hive_dir / "identity.json").is_file()
                and (self._hive_dir / "identity_key.pem").is_file())

    def _identity_file_sig(self) -> Any:
        out = []
        for name in ("identity.json", "identity_key.pem", "identity_cert.pem"):
            try:
                st = (self._hive_dir / name).stat()
                out.append((name, st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((name, None, None))
        return tuple(out)

    def _load_identity(self) -> Any:
        """只读加载蜂群身份（绝不重写 identity.json/私钥/证书）。"""
        if not self._has_identity_files():
            raise WirelessError(NO_IDENTITY_MSG)
        sig = self._identity_file_sig()
        if self._identity is not None and self._identity_sig == sig:
            return self._identity
        d = self._hive_dir
        try:
            meta = json.loads((d / "identity.json").read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                raise ValueError("identity.json 不是对象")
            from cryptography import x509
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec
            from hive.identity import (b64e, fingerprint_from_spki_der,
                                       spki_der_from_private_key)
            key = serialization.load_pem_private_key(
                (d / "identity_key.pem").read_bytes(), password=None)
            if (not isinstance(key, ec.EllipticCurvePrivateKey)
                    or not isinstance(key.curve, ec.SECP256R1)):
                raise ValueError("identity_key.pem 不是 EC P-256 私钥")
            spki = spki_der_from_private_key(key)
            fp = fingerprint_from_spki_der(spki)
            if (meta.get("key_fingerprint") != fp
                    or meta.get("identity_public_key") != b64e(spki)):
                raise ValueError("identity.json 与私钥不匹配")
            cert_path = d / "identity_cert.pem"
            if not cert_path.is_file():
                raise ValueError("缺少 identity_cert.pem")
            x509.load_pem_x509_certificate(cert_path.read_bytes())
            ident = types.SimpleNamespace(
                node_id=str(meta.get("node_id") or ""),
                name=str(meta.get("name") or "电脑助手"),
                key_fingerprint=fp,
                cert_path=cert_path,
                key_path=d / "identity_key.pem",
                data_dir=d,
            )
        except WirelessError:
            raise
        except Exception as exc:
            raise WirelessError("读取电脑蜂群身份失败（身份文件损坏或不完整）") from exc
        self._identity = ident
        self._identity_sig = sig
        if ident.node_id:
            self._pc_node_id = ident.node_id
        return ident

    def _peers_sig(self) -> Any:
        hd = self._hive_dir
        entries = []
        try:
            files = sorted((hd / "trust").glob("*.json"))
        except OSError:
            files = []
        for p in files:
            try:
                st = p.stat()
                entries.append((p.name, st.st_mtime_ns, st.st_size))
            except OSError:
                continue
        nodes_sig = None
        try:
            st = (hd / "nodes.json").stat()
            nodes_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
        ident_sig = None
        try:
            st = (hd / "identity.json").stat()
            ident_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            pass
        return (str(hd), tuple(entries), nodes_sig, ident_sig)

    def _load_snapshot(self, force: bool = False) -> Dict[str, Any]:
        sig = self._peers_sig()
        if not force and self._peers_cache is not None and self._peers_cache_sig == sig:
            return self._peers_cache

        records: Dict[str, Dict[str, Any]] = {}
        try:
            files = sorted((self._hive_dir / "trust").glob("*.json"))
        except OSError:
            files = []
        for p in files:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            nid = str(rec.get("peer_node_id") or rec.get("node_id") or p.stem)
            if not nid:
                continue
            rec = dict(rec)
            rec["peer_node_id"] = nid
            rec.setdefault("trust_status", "revoked")
            records[nid] = rec

        nodes: Dict[str, Dict[str, Any]] = {}
        try:
            nobj = json.loads((self._hive_dir / "nodes.json").read_text(encoding="utf-8"))
        except Exception:
            nobj = None
        if isinstance(nobj, dict) and isinstance(nobj.get("rows"), dict):
            for nid, row in nobj["rows"].items():
                if isinstance(nid, str) and isinstance(row, dict):
                    nodes[nid] = row

        peers: List[Dict[str, Any]] = []
        for nid, rec in records.items():
            if rec.get("trust_status") != "trusted":
                continue
            row = nodes.get(nid) or {}
            cands = _candidate_endpoints(rec, row)
            first_host, first_port = cands[0] if cands else ("", DEFAULT_PEER_PORT)
            name = str(rec.get("peer_name") or rec.get("name")
                       or row.get("name") or nid[:8])
            peers.append({
                "node_id": nid,
                "name": name,
                "host": first_host,
                "port": int(first_port) if first_host else DEFAULT_PEER_PORT,
                "candidates": [f"{h}:{p}" for h, p in cands],
                "trust_status": "trusted",
                "online": None,          # 未探测；连接时才知道
                "wireless_ok": None,
                "connected": bool(self._connected and self._node_id == nid),
            })
        nid = self._read_identity_node_id()
        if nid:
            self._pc_node_id = nid
        snap = {"peers": peers, "records": records, "nodes": nodes}
        self._peers_cache = snap
        self._peers_cache_sig = sig
        return snap

    def peers(self) -> List[Dict[str, Any]]:
        """返回已信任节点列表（按 trust/nodes mtime 缓存）。"""
        if not self._has_identity_files():
            raise WirelessError(NO_IDENTITY_MSG)
        snap = self._load_snapshot()
        with self._lock:
            conn_id = self._node_id if self._connected else ""
        out = []
        for p in snap["peers"]:
            item = dict(p)
            item["candidates"] = list(p.get("candidates") or [])
            item["connected"] = bool(conn_id and p["node_id"] == conn_id)
            out.append(item)
        return out

    # ------------------------------------------------------------------
    # 接入 / 断开 / 状态
    # ------------------------------------------------------------------
    def _make_client(self, identity: Any, rec: Dict[str, Any],
                     host: str, port: int, timeout: float) -> Any:
        return self._client_factory(identity, rec, host, port, timeout)

    def connect(self, node_id: str) -> Dict[str, Any]:
        nid = str(node_id or "").strip()
        if not nid:
            raise WirelessError("缺少 node_id")
        with self._op_lock:
            # 先校验身份与 node_id 是否在信任列表里，再动现有连接：
            # 点错一台/给不存在的 node_id 时不能把正在用的无线连接断掉。
            try:
                identity = self._load_identity()
            except WirelessError as exc:
                with self._lock:
                    if not self._connected:
                        self._error = str(exc)
                raise
            snap = self._load_snapshot(force=True)
            rec = snap["records"].get(nid)
            if not rec or rec.get("trust_status") != "trusted":
                with self._lock:
                    if not self._connected:
                        self._error = NO_TRUST_MSG
                raise WirelessError(NO_TRUST_MSG)
            self.disconnect()
            row = snap["nodes"].get(nid) or {}
            name = str(rec.get("peer_name") or rec.get("name")
                       or row.get("name") or nid[:8])
            base_cands = _candidate_endpoints(rec, row)
            # 换 IP/端口自愈：发现列表里的新地址先探测，成功后再回写 trust。
            disc_cands = _discovery_candidates(getattr(self, "_discovery", None), nid)
            cands = _merge_endpoint_candidates(disc_cands, base_cands)

            results: List[Dict[str, Any]] = []
            chosen: Optional[Tuple[str, int]] = None
            for host, port in cands:
                addr = f"{host}:{port}"
                try:
                    cli = self._make_client(identity, rec, host, port, CONTROL_TIMEOUT)
                    with cli:
                        cli.ping()
                    results.append({"addr": addr, "ok": True, "error": ""})
                    chosen = (host, port)
                    break
                except Exception as exc:
                    results.append({"addr": addr, "ok": False,
                                    "error": _probe_error_text(exc)})

            with self._lock:
                self._last_probe_results = results
                self._node_id = nid
                self._name = name
                self._host = ""
                self._port = 0
                self._error = ""
                self._mic_ok = False
                self._camera_ok = False
                self._mic_error = ""
                self._camera_error = ""
                self._last_mic_bytes = 0
                self._last_camera_at = 0.0
                self._last_mic_at = 0.0
                self._mic_stale_before = 0

            if chosen is None:
                with self._lock:
                    self._error = UNREACHABLE_MSG
                raise WirelessError(UNREACHABLE_MSG)

            host, port = chosen
            # 探测成功且与信任记录不一致 → 写回 trust（保留其它字段），下次直接用新地址。
            _old_host, _old_port = _trust_endpoint(rec)
            if (_old_host, int(_old_port)) != (host, int(port)):
                if _write_trust_endpoint(self._hive_dir, nid, host, port):
                    rec = dict(rec)
                    rec["peer_address"] = host
                    rec["peer_port"] = int(port)
                    self._peers_cache = None
                    self._peers_cache_sig = None
            mic_cli = self._make_client(identity, rec, host, port, MIC_TIMEOUT)
            cam_cli = self._make_client(identity, rec, host, port, CAMERA_TIMEOUT)
            stop_ev = threading.Event()
            first_evt = threading.Event()
            with self._lock:
                self._connected = True
                self._host = host
                self._port = int(port)
                self._error = ""
                self._mic_ring = bytearray(RING_BYTES)
                self._mic_total = 0
                self._mic_cursors = {}
                self._last_mic_bytes = 0
                self._last_mic_at = 0.0
                self._last_camera_at = 0.0
                self._mic_stale_before = 0
                self._mic_cli = mic_cli
                self._cam_cli = cam_cli
                self._cam_identity = identity
                self._cam_rec = dict(rec)
                self._conn_stop = stop_ev
                self._mic_first_evt = first_evt
                self._retry_in_s = 0.0
                th = threading.Thread(target=self._mic_loop, args=(stop_ev,),
                                      daemon=True, name="WirelessMicPump")
                self._mic_thread = th
            th.start()

            # M9：等首块（≤2 s）；首块没来不算 connect 失败，状态里记中文。
            first_evt.wait(FIRST_CHUNK_WAIT)
            with self._lock:
                if self._conn_stop is not stop_ev:
                    return self.status()
                if not self._mic_error and self._mic_total <= 0:
                    self._mic_error = "手机麦克风还没出声（连接正常，稍后自动重试）"
                    self._mic_ok = False
            return self.status()

    def disconnect(self) -> None:
        """停泵 + 关连接；绝不发 /hive/v0/bye（否则手机会把电脑标 down）。"""
        with self._op_lock:
            with self._lock:
                stop_ev = self._conn_stop
                mic_cli = self._mic_cli
                cam_cli = self._cam_cli
                th = self._mic_thread
                self._conn_stop = None
                self._connected = False
                self._mic_cli = None
                self._cam_cli = None
                self._cam_identity = None
                self._cam_rec = {}
                self._mic_thread = None
                self._mic_first_evt = None
                self._mic_ok = False
                self._camera_ok = False
                self._mic_error = ""
                self._camera_error = ""
                self._error = ""
                self._retry_in_s = 0.0
                self._node_id = ""
                self._name = ""
                self._host = ""
                self._port = 0
                self._last_mic_bytes = 0
                self._last_camera_at = 0.0
                self._last_mic_at = 0.0
                self._mic_stale_before = 0
                self._mic_cursors = {}
                self._mic_total = 0
                self._mic_ring = bytearray(RING_BYTES)
            if stop_ev is not None:
                stop_ev.set()
            for cli in (mic_cli, cam_cli):
                if cli is not None:
                    try:
                        cli.close()
                    except Exception:
                        pass
            if th is not None and th is not threading.current_thread():
                try:
                    th.join(timeout=3.0)
                except Exception:
                    pass

    def stop(self) -> None:
        self.disconnect()

    def is_connected(self) -> bool:
        with self._lock:
            return bool(self._connected)

    def mic_ready(self) -> bool:
        """当前麦克风是否确实可用：已连接 + 泵在跑 + 最近一次请求成功（无 mic_error）。

        不能用 _mic_total > 0 做门槛：连接内累计量在失效后不清零，会让
        /api/attach/mic.pcm 在取消授权/掉线后误走 200 空流（W1-1）。
        """
        with self._lock:
            th = self._mic_thread
            return bool(self._connected and self._mic_ok and not self._mic_error
                        and th is not None and th.is_alive())

    def status(self) -> Dict[str, Any]:
        with self._lock:
            err = (self._mic_error or self._camera_error or "") if self._connected else self._error
            return {
                "ok": True,
                "connected": bool(self._connected),
                "node_id": self._node_id,
                "name": self._name,
                "host": self._host,
                "port": int(self._port or 0),
                "mic_ok": bool(self._mic_ok),
                "camera_ok": bool(self._camera_ok),
                "error": err,
                "mic_error": self._mic_error,
                "camera_error": self._camera_error,
                "last_mic_bytes": int(self._last_mic_bytes),
                "last_camera_at": float(self._last_camera_at or 0.0),
                "last_mic_at": float(self._last_mic_at or 0.0),
                "sent_bytes": int(self._mic_total),
                "hive_dir": str(self._hive_dir),
                "pc_node_id": self._pc_node_id,
                "candidates": [dict(c) for c in self._last_probe_results],
                "retry_in_s": float(self._retry_in_s or 0.0),
            }

    # ------------------------------------------------------------------
    # 麦克风：单泵 + 10 秒环 + 每连接游标
    # ------------------------------------------------------------------
    def create_mic_cursor(self) -> Optional[MicCursor]:
        with self._lock:
            if not self._connected or self._conn_stop is None or self._conn_stop.is_set():
                return None
            # 从最近 ≤1 秒的缓冲起读（不吐更早的积压）；出错恢复后跳过出错前的旧数据。
            pos = max(0, self._mic_total - MIC_PREFETCH_BYTES, self._mic_stale_before)
            pos = min(pos, self._mic_total) & ~1
            cid = self._next_cursor_id
            self._next_cursor_id += 1
            cur = MicCursor(cid, pos, self._conn_stop)
            self._mic_cursors[cid] = cur
            return cur

    def close_mic_cursor(self, cur: Optional[MicCursor]) -> None:
        if cur is None:
            return
        with self._lock:
            self._mic_cursors.pop(cur.cid, None)

    def iter_mic(self, cur: MicCursor):
        """同步生成器：从环形缓冲按游标取 PCM 块（16 kHz mono s16le）。"""
        try:
            while not cur.stop_event.is_set():
                with self._lock:
                    if not self._connected or self._conn_stop is not cur.stop_event:
                        break
                    # W2-2：在途流出错（取消授权/关蜂群等）后尽快结束生成器，
                    # 让 HTTP 响应关闭、客户端收到 EOF，而不是静默挂住。
                    if self._mic_error:
                        break
                    total = self._mic_total
                    cap = len(self._mic_ring)
                    avail = total - cur.pos
                    chunk = b""
                    if avail > 0:
                        if avail > cap:
                            lost = avail - cap
                            cur.pos += lost
                            cur.skipped_bytes += lost
                            cur.skipped_chunks += max(1, (lost + 3199) // 3200)
                            avail = cap
                        want = min(avail, MAX_MIC_CHUNK) & ~1
                        if want > 0:
                            start = cur.pos % cap
                            first = min(want, cap - start)
                            chunk = bytes(self._mic_ring[start:start + first])
                            if first < want:
                                chunk += bytes(self._mic_ring[:want - first])
                            cur.pos += want
                if chunk:
                    yield chunk
                else:
                    cur.stop_event.wait(0.05)
        finally:
            self.close_mic_cursor(cur)

    def _append_mic_locked(self, data: bytes) -> None:
        ring = self._mic_ring
        cap = len(ring)
        if len(data) > cap:
            data = data[-cap:]
        n = len(data)
        start = self._mic_total % cap
        first = min(n, cap - start)
        ring[start:start + first] = data[:first]
        if first < n:
            ring[0:n - first] = data[first:]
        self._mic_total += n
        self._last_mic_at = time.time()
        self._last_mic_bytes = n

    def _mic_loop(self, stop_ev: threading.Event) -> None:
        backoff_idx = 0
        first_done = False

        def record_fail(msg: str, delay: float) -> None:
            nonlocal first_done
            with self._lock:
                if self._conn_stop is not stop_ev:
                    return
                self._mic_ok = False
                self._mic_error = msg
                self._retry_in_s = float(delay)
                self._mic_stale_before = self._mic_total
            if not first_done:
                first_done = True
                with self._lock:
                    evt = self._mic_first_evt
                if evt is not None and self._conn_stop is stop_ev:
                    evt.set()

        while not stop_ev.is_set():
            with self._lock:
                if self._conn_stop is not stop_ev or not self._connected:
                    break
                cli = self._mic_cli
                first_evt = self._mic_first_evt
            if cli is None:
                break
            try:
                status, hdrs, raw = cli.request_raw_headers(
                    "POST", OPS_PATH,
                    body={"op": "mic.chunk", "args": {"ms": MIC_CHUNK_MS}},
                    timeout=MIC_TIMEOUT,
                )
            except HiveError as exc:
                delay = MIC_BACKOFFS[min(backoff_idx, len(MIC_BACKOFFS) - 1)]
                backoff_idx += 1
                if exc.code in ("forbidden", "unauthorized"):
                    msg = "手机连接被拒绝（证书或信任记录不符，请重新配对）"
                elif exc.code in ("unavailable", "unreachable") or exc.status is None:
                    msg = UNREACHABLE_MSG
                else:
                    msg = _safe_error_text(exc.message, MIC_UNAVAILABLE_MSG)
                record_fail(msg, delay)
                if stop_ev.wait(delay):
                    break
                with self._lock:
                    if self._conn_stop is stop_ev:
                        self._retry_in_s = 0.0
                continue
            except Exception as exc:
                delay = MIC_BACKOFFS[min(backoff_idx, len(MIC_BACKOFFS) - 1)]
                backoff_idx += 1
                msg = LINK_LOST_MSG if _is_transport_exception(exc) else MIC_UNAVAILABLE_MSG
                record_fail(msg, delay)
                if stop_ev.wait(delay):
                    break
                with self._lock:
                    if self._conn_stop is stop_ev:
                        self._retry_in_s = 0.0
                continue

            if status == 200:
                ctype = str((hdrs or {}).get("content-type") or "").lower()
                data = bytes(raw or b"")
                if "application/json" in ctype:
                    _code, msg = _decode_error_body(data)
                    record_fail(_safe_error_text(msg, "手机回复格式不对（期望音频数据）"), 1.0)
                    try:
                        cli.close()
                    except Exception:
                        pass
                    if stop_ev.wait(1.0):
                        break
                    with self._lock:
                        if self._conn_stop is stop_ev:
                            self._retry_in_s = 0.0
                    continue
                if len(data) % 2:
                    data = data[:-1]
                if not data:
                    record_fail("手机麦克风没有返回数据", 0.5)
                    if stop_ev.wait(0.5):
                        break
                    with self._lock:
                        if self._conn_stop is stop_ev:
                            self._retry_in_s = 0.0
                    continue
                with self._lock:
                    if self._conn_stop is not stop_ev or not self._connected:
                        break
                    self._append_mic_locked(data)
                    self._mic_ok = True
                    self._mic_error = ""
                    self._retry_in_s = 0.0
                if not first_done:
                    first_done = True
                    if first_evt is not None and self._conn_stop is stop_ev:
                        first_evt.set()
                backoff_idx = 0
                continue

            msg, kind = _map_http_error(status, raw, "mic.chunk")
            try:
                cli.close()
            except Exception:
                pass
            if kind == "unauthorized":
                delay = 0.5
            elif kind == "forbidden":
                delay = MIC_FORBIDDEN_BACKOFF
            elif kind == "rate_limited":
                delay = 1.0
            elif kind == "unavailable":
                delay = 0.5
            else:
                delay = 1.0
            record_fail(msg, delay)
            if stop_ev.wait(delay):
                break
            with self._lock:
                if self._conn_stop is stop_ev:
                    self._retry_in_s = 0.0

    # ------------------------------------------------------------------
    # 摄像头：单条常驻连接 + 串行锁（连接级失败自动重连重试一次）
    # ------------------------------------------------------------------
    def _note_camera_error(self, stop_ev: Any, msg: str) -> None:
        """只给当前连接记 camera 错误（旧连接/已断开时不污染新状态）。"""
        with self._lock:
            if self._connected and self._conn_stop is stop_ev:
                self._camera_ok = False
                self._camera_error = msg

    def _drop_camera_client(self, cli: Any) -> None:
        """关掉旧 camera 客户端，并清掉仍指向它的 _cam_cli。"""
        with self._lock:
            if cli is not None and self._cam_cli is cli:
                self._cam_cli = None
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass

    def _new_camera_client(self, expect_stop: Any = None) -> Any:
        """为当前连接新建一个 camera 客户端（不碰旧 _cam_cli）。

        expect_stop 非空时只允许给同一代连接重建：旧连接上迟到的失败重试
        不会误用新连接的身份/端点把新连接的 _cam_cli 换掉。
        """
        with self._lock:
            if not self._connected:
                return None
            stop_ev = self._conn_stop
            if expect_stop is not None and stop_ev is not expect_stop:
                return None
            ident = self._cam_identity
            rec = dict(self._cam_rec or {})
            host = self._host
            port = int(self._port or 0)
        if stop_ev is None or ident is None or not rec or not host or not port:
            return None
        try:
            cli = self._make_client(ident, rec, host, port, CAMERA_TIMEOUT)
        except Exception:
            return None
        with self._lock:
            if not self._connected or self._conn_stop is not stop_ev:
                try:
                    cli.close()
                except Exception:
                    pass
                return None
            self._cam_cli = cli
        return cli

    def _camera_snapshot_once(self, cli: Any) -> Tuple[str, Optional[bytes], str, bool]:
        """发一次 camera.snapshot。

        返回 (kind, jpeg, 中文错误, 失败后是否关闭连接)：
          kind="ok"    成功
          kind="conn"  连接级失败（unavailable / 连接关闭 / 被拒 / 超时 / broken pipe）
          kind="biz"   业务错误（403/429/503/401/非 JPEG），不重试
        """
        try:
            status, _hdrs, raw = cli.request_raw_headers(
                "POST", OPS_PATH,
                body={"op": "camera.snapshot", "args": {}},
                timeout=CAMERA_REQUEST_TIMEOUT,
            )
        except HiveError as exc:
            if exc.code in ("forbidden", "unauthorized"):
                return ("biz", None,
                        "手机连接被拒绝（证书或信任记录不符，请重新配对）", True)
            if exc.code in ("unavailable", "unreachable"):
                return "conn", None, UNREACHABLE_MSG, True
            return "biz", None, _safe_error_text(exc.message, CAMERA_UNAVAILABLE_MSG), True
        except Exception as exc:
            if _is_transport_exception(exc):
                return "conn", None, LINK_LOST_MSG, True
            return "biz", None, CAMERA_UNAVAILABLE_MSG, True

        if status != 200:
            # 403 未授权 / 429 限速 / 503 手机中文错 / 401 等业务错误：不重试，按原样映射
            msg, _kind = _map_http_error(status, raw, "camera.snapshot")
            return "biz", None, msg, True

        data = bytes(raw or b"")
        if not data or not data.startswith(b"\xff\xd8"):
            return "biz", None, "手机返回的不是 JPEG 画面", False
        return "ok", data, "", False

    def fetch_camera_jpeg(self) -> Tuple[Optional[bytes], str]:
        """发一次 camera.snapshot；成功返回 (JPEG 字节, "")，失败 (None, 中文)。

        W2-1：遇到连接级失败（蜂群重启 / 手机 10 分钟空闲断连后死 socket）时，
        关掉旧 _cam_cli → 立刻重连一次并重试 snapshot；重试成功清 camera_error 返回
        JPEG（第一次请求就 200）；重试仍失败才记中文 error 并保持关连接。
        403/429/503 等业务错误不重试。
        """
        with self._cam_lock:
            with self._lock:
                if not self._connected:
                    return None, "手机摄像头未接入（无线）"
                stop_ev = self._conn_stop
                cli = self._cam_cli
            if cli is None:
                cli = self._new_camera_client(stop_ev)
                if cli is None:
                    msg = CAMERA_UNAVAILABLE_MSG
                    self._note_camera_error(stop_ev, msg)
                    return None, msg

            kind, data, msg, close_on_fail = self._camera_snapshot_once(cli)
            if kind == "conn":
                # 旧连接已不可信 → 关掉 → 只重连一次 → 重试一次 snapshot。
                self._drop_camera_client(cli)
                new_cli = self._new_camera_client(stop_ev)
                if new_cli is None:
                    err = msg or CAMERA_UNAVAILABLE_MSG
                    self._note_camera_error(stop_ev, err)
                    return None, err
                cli = new_cli
                kind, data, msg, close_on_fail = self._camera_snapshot_once(cli)

            if kind != "ok" or not data:
                err = msg or CAMERA_UNAVAILABLE_MSG
                self._note_camera_error(stop_ev, err)
                if close_on_fail:
                    try:
                        cli.close()
                    except Exception:
                        pass
                return None, err

            with self._lock:
                if self._connected and self._conn_stop is stop_ev:
                    self._camera_ok = True
                    self._camera_error = ""
                    self._last_camera_at = time.time()
            return data, ""

    # ------------------------------------------------------------------
    # 手机提示屏：一次性客户端 + 独立锁（不抢 mic/camera 的锁）
    # ------------------------------------------------------------------
    def _new_screen_client(self, expect_stop: Any = None) -> Any:
        """为当前连接新建一个提示屏一次性客户端（不写 _cam_cli）。

        建好后若连接代号已变，返回 None 并关掉这个客户端。
        """
        with self._lock:
            if not self._connected:
                return None
            stop_ev = self._conn_stop
            if expect_stop is not None and stop_ev is not expect_stop:
                return None
            ident = self._cam_identity
            rec = dict(self._cam_rec or {})
            host = self._host
            port = int(self._port or 0)
        if stop_ev is None or ident is None or not rec or not host or not port:
            return None
        try:
            cli = self._make_client(ident, rec, host, port, SCREEN_TIMEOUT)
        except Exception:
            return None
        with self._lock:
            if not self._connected or self._conn_stop is not stop_ev:
                try:
                    cli.close()
                except Exception:
                    pass
                return None
        return cli

    def _screen_show_once(self, cli: Any, text: str,
                          duration_ms: int) -> Tuple[str, int, str]:
        """发一次 screen.show。

        返回 (kind, duration_ms, 中文错误)：kind ∈ ok / conn / biz。
        只有连接级失败（kind=conn）才由 show_screen 重连重试一次。
        """
        try:
            status, _hdrs, raw = cli.request_raw_headers(
                "POST", OPS_PATH,
                body={"op": "screen.show",
                      "args": {"text": text, "duration_ms": int(duration_ms)}},
                timeout=SCREEN_REQUEST_TIMEOUT,
            )
        except HiveError as exc:
            if exc.code in ("forbidden", "unauthorized"):
                return "biz", 0, SCREEN_REJECTED_CONN_MSG
            if exc.code in ("unavailable", "unreachable"):
                return "conn", 0, SCREEN_TIMEOUT_MSG
            return "biz", 0, _safe_error_text(exc.message, SCREEN_BAD_REPLY_MSG)
        except Exception as exc:
            if _is_transport_exception(exc):
                return "conn", 0, SCREEN_TIMEOUT_MSG
            return "biz", 0, SCREEN_BAD_REPLY_MSG

        if status != 200:
            body_code, body_msg = _decode_error_body(raw)
            if body_code == "forbidden":
                return "biz", 0, SCREEN_FORBIDDEN_MSG
            if body_code == "rate_limited":
                return "biz", 0, SCREEN_RATE_MSG
            if body_code == "unavailable":
                if body_msg == "手机端不支持（请升级 MU）":
                    return "biz", 0, "手机上的 MU 版本太旧：请升级到 2.14 再试"
                return "biz", 0, SCREEN_NOT_OPEN_MSG
            if body_code == "bad_request":
                return "biz", 0, SCREEN_BAD_REQUEST_MSG
            if body_code == "unauthorized":
                return "biz", 0, "手机连接已过期：请重新点一次「连接」"
            # 没有可用业务码（或 MU 版本太旧没有信封）时按 HTTP 状态兜底
            if status == 403:
                return "biz", 0, SCREEN_FORBIDDEN_MSG
            if status == 429:
                return "biz", 0, SCREEN_RATE_MSG
            if status == 503:
                if body_msg == "手机端不支持（请升级 MU）":
                    return "biz", 0, "手机上的 MU 版本太旧：请升级到 2.14 再试"
                return "biz", 0, SCREEN_NOT_OPEN_MSG
            if status == 400:
                return "biz", 0, SCREEN_BAD_REQUEST_MSG
            if status == 401:
                return "biz", 0, "手机连接已过期：请重新点一次「连接」"
            return "biz", 0, _safe_error_text(
                body_msg, "手机返回错误（HTTP %d）" % status)

        try:
            obj = json.loads(bytes(raw or b"").decode("utf-8"))
        except Exception:
            return "biz", 0, SCREEN_BAD_REPLY_MSG
        if not isinstance(obj, dict):
            return "biz", 0, SCREEN_BAD_REPLY_MSG
        body: Any = obj
        if isinstance(obj.get("body"), dict) and obj.get("ok") is not True:
            body = obj["body"]
        if not isinstance(body, dict):
            return "biz", 0, SCREEN_BAD_REPLY_MSG
        if body.get("ok") is not True:
            return "biz", 0, SCREEN_BAD_REPLY_MSG
        result = body.get("result")
        if not isinstance(result, dict) or result.get("shown") is not True:
            return "biz", 0, SCREEN_BAD_REPLY_MSG
        shown_ms = result.get("duration_ms")
        if isinstance(shown_ms, bool) or not isinstance(shown_ms, int):
            return "biz", 0, SCREEN_BAD_REPLY_MSG
        return "ok", int(shown_ms), ""

    def show_screen(self, text: Any, duration_ms: int = 30000) -> Dict[str, Any]:
        """向手机前台「提示屏」页面发一句话（无线蜂群专属）。

        成功 {"ok": True, "duration_ms": N}；
        失败 {"ok": False, "kind": "bad_request|not_connected|transport|biz", "error": 中文}。
        不修改 status() 字段，不碰 mic/camera 状态，不打印文本，不写盘。
        """
        text = str(text or "").strip()
        if not text or len(text) > 200:
            return {"ok": False, "kind": "bad_request", "error": "提示内容要 1–200 个字"}
        if (isinstance(duration_ms, bool) or not isinstance(duration_ms, int)
                or duration_ms < 1000 or duration_ms > 600000):
            return {"ok": False, "kind": "bad_request", "error": "显示时长要 1–600 秒"}
        with self._screen_lock:
            with self._lock:
                if not self._connected:
                    return {"ok": False, "kind": "not_connected",
                            "error": SCREEN_NOT_CONNECTED_MSG}
                stop_ev = self._conn_stop
            cli = self._new_screen_client(stop_ev)
            if cli is None:
                return {"ok": False, "kind": "not_connected",
                        "error": SCREEN_NOT_CONNECTED_MSG}
            try:
                kind, shown_ms, err = self._screen_show_once(cli, text, duration_ms)
                if kind == "conn":
                    try:
                        cli.close()
                    except Exception:
                        pass
                    cli = None
                    retry_cli = self._new_screen_client(stop_ev)
                    if retry_cli is None:
                        return {"ok": False, "kind": "transport",
                                "error": err or SCREEN_TIMEOUT_MSG}
                    cli = retry_cli
                    kind, shown_ms, err = self._screen_show_once(cli, text, duration_ms)
                if kind == "ok":
                    return {"ok": True, "duration_ms": int(shown_ms)}
                return {"ok": False,
                        "kind": "transport" if kind == "conn" else "biz",
                        "error": err or (SCREEN_TIMEOUT_MSG if kind == "conn"
                                         else SCREEN_BAD_REPLY_MSG)}
            finally:
                if cli is not None:
                    try:
                        cli.close()
                    except Exception:
                        pass