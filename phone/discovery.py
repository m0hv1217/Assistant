# -*- coding: utf-8 -*-
"""监听手机的 UDP 广播（Discovery.kt 每 4 秒发一次，端口 8931）。

广播内容：{"t":"mu-announce","id","name","port","ai","ts"}
只关心 id/name/port/ai；15 秒没再听到就判离线。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from typing import Any, Callable

DISCOVERY_PORT = 8931
STALE_SEC = 15.0


def parse_announce(raw: bytes) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw.decode("utf-8-sig", "replace"))
    except Exception:
        return None
    if not isinstance(obj, dict) or obj.get("t") != "mu-announce":
        return None
    node_id = str(obj.get("id") or "").strip()
    try:
        port = int(obj.get("port") or 0)
    except Exception:
        return None
    if port <= 0:
        return None
    ai = obj.get("ai")
    if isinstance(ai, str):
        try:
            ai = json.loads(ai)
        except Exception:
            ai = {}
    if not isinstance(ai, dict):
        ai = {}
    return {
        "id": node_id,
        "name": str(obj.get("name") or "目-MU 手机").strip() or "目-MU 手机",
        "port": port,
        "ai": ai,
        "ts": int(obj.get("ts") or 0),
    }


class Discovery:
    def __init__(self, port: int = DISCOVERY_PORT, stale_sec: float = STALE_SEC,
                 on_announce: Callable[[dict[str, Any], str], None] | None = None):
        self.port = int(port)
        self.stale_sec = float(stale_sec)
        self.on_announce = on_announce
        self._lock = threading.Lock()
        self._nodes: dict[str, dict] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error = ""

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="Phone-Discovery",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._thread = None

    def _loop(self) -> None:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except OSError:
                pass
            sock.bind(("0.0.0.0", self.port))
            sock.settimeout(1.0)
        except OSError as exc:
            self.error = f"UDP {self.port} 打不开（{exc}）"
            print(f"[手机网关] {self.error}，已跳过自动发现；"
                  f"可在 config/phone.json 手填 phone.host")
            try:
                if sock is not None:
                    sock.close()
            except Exception:
                pass
            return

        print(f"[手机网关] 正在监听 MU 广播（UDP {self.port}）")
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                self._prune()
                continue
            except OSError:
                break
            self.handle_payload(data, addr[0] if addr else "")
            self._prune()
        try:
            sock.close()
        except Exception:
            pass

    def handle_payload(self, data: bytes, host: str) -> bool:
        info = parse_announce(data)
        if info is None:
            return False
        key = info["id"] or f"{host}:{info['port']}"
        node = dict(info)
        node["host"] = host
        node["last_seen"] = time.time()
        with self._lock:
            self._nodes[key] = node
        if self.on_announce is not None:
            try:
                self.on_announce(node, host)
            except Exception:
                pass
        return True

    def _prune(self) -> None:
        deadline = time.time() - self.stale_sec
        with self._lock:
            stale = [key for key, node in self._nodes.items()
                     if node["last_seen"] < deadline]
            for key in stale:
                self._nodes.pop(key, None)

    def best(self) -> dict | None:
        """最近 15 秒听到的那台手机；没有返回 None。"""
        self._prune()
        with self._lock:
            if not self._nodes:
                return None
            newest = max(self._nodes.values(), key=lambda n: n["last_seen"])
            return dict(newest)

    def nodes(self) -> list[dict]:
        self._prune()
        with self._lock:
            return [dict(n) for n in self._nodes.values()]


def make_announce_payload(node_id: str, name: str, port: int,
                          ai: dict[str, Any] | None = None) -> bytes:
    """自测/诊断用：生成一条和手机同格式的广播。"""
    obj = {
        "t": "mu-announce",
        "id": node_id,
        "name": name,
        "port": int(port),
        "ai": ai or {},
        "ts": int(time.time() * 1000),
    }
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")
