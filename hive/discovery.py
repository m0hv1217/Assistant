# -*- coding: utf-8 -*-
"""UDP 发现：hive-announce 广播、监听、候选表（15 秒过期）。

安全边界：广播只用于定位线索，不携带私钥、配对码、token；身份只在 TLS+SPKI 阶段验证。
"""
from __future__ import annotations

import ctypes
import json
import re
import select
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import DISCOVERY_INTERVAL_S, DISCOVERY_TTL_MS, PROTO
from .identity import is_hex32, validate_uuid4
from .wire import now_ms

ANNOUNCE_TYPE = "hive-announce"
ALLOWED_ANNOUNCE_KEYS = (
    "node_id", "boot_id", "name", "port", "pairing", "pair_port",
    "caps_schema_version", "caps_revision", "caps_digest", "ts",
)


def make_announce(fields: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "t": ANNOUNCE_TYPE,
        "v": 0,
        "proto": PROTO,
    }
    for key in ALLOWED_ANNOUNCE_KEYS:
        if key in fields and fields[key] is not None:
            out[key] = fields[key]
    if "pairing" in out:
        out["pairing"] = bool(out["pairing"])
    if not out["pairing"]:
        out.pop("pair_port", None)
    if out.get("ts") is None:
        out["ts"] = now_ms() if now is None else int(now)
    return out


def parse_announce(data: bytes, self_node_id: str) -> Optional[Dict[str, Any]]:
    """解析一条 hive-announce；非 hive-announce、畸形报文、自报一律返回 None。"""
    try:
        text = data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else str(data)
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("t") != ANNOUNCE_TYPE:
        return None
    if obj.get("v") != 0 or obj.get("proto") != PROTO:
        return None
    node_id = obj.get("node_id")
    if not validate_uuid4(node_id) or node_id == self_node_id:
        return None
    name = obj.get("name")
    if not isinstance(name, str) or not name:
        name = node_id[:8]
    port = obj.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    pairing = bool(obj.get("pairing", False))
    pair_port = None
    if pairing:
        pp = obj.get("pair_port")
        if isinstance(pp, bool) or not isinstance(pp, int) or not (1 <= pp <= 65535):
            return None
        pair_port = pp
    caps_schema_version = obj.get("caps_schema_version")
    caps_revision = obj.get("caps_revision")
    caps_digest = obj.get("caps_digest")
    if isinstance(caps_schema_version, bool) or not isinstance(caps_schema_version, int):
        return None
    if isinstance(caps_revision, bool) or not isinstance(caps_revision, int):
        return None
    if not isinstance(caps_digest, str) or not caps_digest.startswith("sha256:"):
        return None
    boot_id = obj.get("boot_id")
    if boot_id is not None and not is_hex32(boot_id.lower() if isinstance(boot_id, str) else ""):
        return None
    ts = obj.get("ts")
    if ts is not None and (isinstance(ts, bool) or not isinstance(ts, int)):
        return None
    return {
        "node_id": node_id,
        "boot_id": boot_id,
        "name": name[:64],
        "port": port,
        "pairing": pairing,
        "pair_port": pair_port,
        "caps_schema_version": caps_schema_version,
        "caps_revision": caps_revision,
        "caps_digest": caps_digest,
        "ts": ts,
    }


def _ip_to_int(ip: str) -> Optional[int]:
    try:
        return struct.unpack("!I", socket.inet_aton(ip))[0]
    except OSError:
        return None


def _directed_broadcast(ip: str, mask: str) -> Optional[str]:
    ip_i = _ip_to_int(ip)
    mask_i = _ip_to_int(mask)
    if ip_i is None or mask_i is None:
        return None
    brd = (ip_i | (~mask_i & 0xFFFFFFFF)) & 0xFFFFFFFF
    return socket.inet_ntoa(struct.pack("!I", brd))


def _windows_broadcast_targets() -> List[str]:
    """用 iphlpapi.GetAdaptersInfo 枚举 IPv4 网卡的定向广播地址。"""
    from ctypes import wintypes

    class IP_ADDR_STRING(ctypes.Structure):
        pass

    IP_ADDR_STRING._fields_ = [
        ("Next", ctypes.POINTER(IP_ADDR_STRING)),
        ("IpAddress", ctypes.c_char * 16),
        ("IpMask", ctypes.c_char * 16),
        ("Context", wintypes.DWORD),
    ]

    class IP_ADAPTER_INFO(ctypes.Structure):
        pass

    IP_ADAPTER_INFO._fields_ = [
        ("Next", ctypes.POINTER(IP_ADAPTER_INFO)),
        ("ComboIndex", wintypes.DWORD),
        ("AdapterName", ctypes.c_char * 260),
        ("Description", ctypes.c_char * 132),
        ("AddressLength", wintypes.UINT),
        ("Address", ctypes.c_ubyte * 8),
        ("Index", wintypes.DWORD),
        ("Type", wintypes.UINT),
        ("DhcpEnabled", wintypes.UINT),
        ("CurrentIpAddress", ctypes.POINTER(IP_ADDR_STRING)),
        ("IpAddressList", IP_ADDR_STRING),
        ("GatewayList", IP_ADDR_STRING),
        ("DhcpServer", IP_ADDR_STRING),
        ("HaveWins", wintypes.BOOL),
        ("PrimaryWinsServer", IP_ADDR_STRING),
        ("SecondaryWinsServer", IP_ADDR_STRING),
        ("LeaseObtained", ctypes.c_int64),
        ("LeaseExpires", ctypes.c_int64),
    ]

    targets: List[str] = []
    iphlpapi = ctypes.WinDLL("iphlpapi")
    size = wintypes.ULONG(0)
    ret = iphlpapi.GetAdaptersInfo(None, ctypes.byref(size))
    if ret not in (0, 111) or size.value == 0:
        return targets
    buf = ctypes.create_string_buffer(size.value)
    ret = iphlpapi.GetAdaptersInfo(buf, ctypes.byref(size))
    if ret != 0:
        return targets
    ptr = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_INFO))
    while ptr:
        info = ptr.contents
        node = info.IpAddressList
        while True:
            ip = node.IpAddress.decode("ascii", "ignore").strip()
            mask = node.IpMask.decode("ascii", "ignore").strip()
            if ip and ip != "0.0.0.0" and not ip.startswith("127.") and mask:
                brd = _directed_broadcast(ip, mask)
                if brd and brd not in targets:
                    targets.append(brd)
            if not node.Next:
                break
            node = node.Next.contents
        if not info.Next:
            break
        ptr = info.Next
    return targets


def _posix_broadcast_targets() -> List[str]:
    targets: List[str] = []
    try:
        import psutil  # type: ignore
        for _name, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if getattr(a, "family", None) == socket.AF_INET and a.broadcast and a.broadcast not in targets:
                    targets.append(a.broadcast)
        if targets:
            return targets
    except Exception:
        pass
    try:
        proc = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                              text=True, timeout=1.0, check=False)
        for line in proc.stdout.splitlines():
            m = re.search(r"\bbrd\s+(\d+\.\d+\.\d+\.\d+)", line)
            if m and m.group(1) not in targets:
                targets.append(m.group(1))
    except Exception:
        pass
    if not targets:
        try:
            host = socket.gethostname()
            for info in socket.getaddrinfo(host, None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith("127.") and ip != "0.0.0.0":
                    brd = ".".join(ip.split(".")[:3] + ["255"])
                    if brd not in targets:
                        targets.append(brd)
        except Exception:
            pass
    return targets


def get_broadcast_targets() -> List[str]:
    """所有 IPv4 接口广播地址 + 255.255.255.255（失败安全，永不抛）。"""
    targets: List[str] = []
    try:
        import os as _os
        if _os.name == "nt":
            try:
                targets.extend(_windows_broadcast_targets())
            except Exception:
                try:
                    targets.extend(_posix_broadcast_targets())
                except Exception:
                    pass
        else:
            try:
                targets.extend(_posix_broadcast_targets())
            except Exception:
                pass
    except Exception:
        pass
    for extra in ("255.255.255.255", "127.255.255.255"):
        if extra not in targets:
            targets.append(extra)
    return [t for t in targets if t]


class Discovery:
    def __init__(self, node_id: str, announce_fields_fn: Callable[[], Dict[str, Any]],
                 port: int, log: Optional[Callable[[str], None]] = None,
                 now_fn: Callable[[], int] = now_ms,
                 broadcast_interval: float = DISCOVERY_INTERVAL_S,
                 candidate_ttl_ms: int = DISCOVERY_TTL_MS,
                 targets_fn: Callable[[], List[str]] = get_broadcast_targets):
        self.node_id = node_id
        self.announce_fields_fn = announce_fields_fn
        self.port = int(port)
        self.log = log or (lambda _m: None)
        self.now_fn = now_fn
        self.broadcast_interval = float(broadcast_interval)
        self.candidate_ttl_ms = int(candidate_ttl_ms)
        self.targets_fn = targets_fn
        self._lock = threading.RLock()
        self._candidates: Dict[str, Dict[str, Any]] = {}
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._last_broadcast_mono = 0.0
        self._last_bind_error_log = 0.0
        self._targets_cache: List[str] = []
        self._targets_cache_at = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="hive-discovery", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)

    def announce_now(self) -> None:
        self._wake.set()

    def _open_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("0.0.0.0", self.port))
            sock.settimeout(0.25)
            return sock
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise

    def _targets(self) -> List[str]:
        mono = time.monotonic()
        if self._targets_cache and mono - self._targets_cache_at < 30.0:
            return list(self._targets_cache)
        try:
            vals = self.targets_fn()
        except Exception:
            vals = []
        if not vals:
            vals = ["255.255.255.255"]
        self._targets_cache = list(dict.fromkeys(vals))
        self._targets_cache_at = mono
        return list(self._targets_cache)

    def _broadcast_once(self) -> None:
        with self._lock:
            sock = self._sock
        if sock is None:
            return
        try:
            fields = dict(self.announce_fields_fn())
        except Exception:
            return
        packet = make_announce(fields, now=self.now_fn())
        data = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        for target in self._targets():
            try:
                sock.sendto(data, (target, self.port))
            except OSError:
                pass

    def _ingest_packet(self, data: bytes, src_ip: str) -> bool:
        parsed = parse_announce(data, self.node_id)
        if not parsed:
            return False
        now = self.now_fn()
        entry = {
            "node_id": parsed["node_id"],
            "name": parsed["name"],
            "address": src_ip,
            "port": parsed["port"],
            "pairing": parsed["pairing"],
            "pair_port": parsed["pair_port"],
            "last_heard_ms": now,
            "boot_id": parsed.get("boot_id"),
            "caps_schema_version": parsed.get("caps_schema_version"),
            "caps_revision": parsed.get("caps_revision"),
            "caps_digest": parsed.get("caps_digest"),
        }
        with self._lock:
            self._candidates[parsed["node_id"]] = entry
        return True

    def get_discovered(self, now: Optional[int] = None) -> List[Dict[str, Any]]:
        current = self.now_fn() if now is None else int(now)
        with self._lock:
            expired = [nid for nid, row in self._candidates.items()
                       if current - int(row.get("last_heard_ms", 0)) > self.candidate_ttl_ms]
            for nid in expired:
                self._candidates.pop(nid, None)
            rows = [dict(v) for v in self._candidates.values()]
        rows.sort(key=lambda r: r["node_id"])
        return rows

    def find_by_address(self, address: str, require_pairing: bool = True) -> List[Dict[str, Any]]:
        rows = []
        for row in self.get_discovered():
            if row.get("address") != address:
                continue
            if require_pairing and not row.get("pairing"):
                continue
            rows.append(row)
        return rows

    def _run(self) -> None:
        next_bind = 0.0
        while not self._stop.is_set():
            mono = time.monotonic()
            if self._sock is None:
                if mono < next_bind:
                    self._stop.wait(min(0.25, max(0.02, next_bind - mono)))
                    continue
                try:
                    sock = self._open_socket()
                    with self._lock:
                        self._sock = sock
                    self._last_broadcast_mono = 0.0
                except Exception as exc:
                    next_bind = mono + 2.0
                    if mono - self._last_bind_error_log >= 30.0:
                        self._last_bind_error_log = mono
                        self.log(f"[hive] 发现端口 UDP {self.port} 绑定失败：{type(exc).__name__}；稍后重试（不影响本地功能）")
                    continue

            sock = self._sock
            if sock is None:
                continue
            timeout = 0.0 if self._wake.is_set() else 0.25
            try:
                readable, _, _ = select.select([sock], [], [], timeout)
            except (OSError, ValueError):
                with self._lock:
                    self._sock = None
                try:
                    sock.close()
                except Exception:
                    pass
                continue
            if readable:
                while True:
                    try:
                        data, addr = sock.recvfrom(65535)
                    except (socket.timeout, BlockingIOError):
                        break
                    except OSError:
                        break
                    self._ingest_packet(data, addr[0])

            now_mono = time.monotonic()
            wake = self._wake.is_set()
            if wake or now_mono - self._last_broadcast_mono >= self.broadcast_interval:
                self._wake.clear()
                self._broadcast_once()
                self._last_broadcast_mono = now_mono