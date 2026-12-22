# -*- coding: utf-8 -*-
"""原子写盘、计数器、信任记录、节点表与审计日志存储。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .wire import now_ms


def chmod_private(path: Path, mode: int = 0o600) -> None:
    """POSIX 上设 0600；Windows 只支持只读位，调用本身无实际权限效果。"""
    try:
        os.chmod(str(path), mode)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            chmod_private(tmp, mode)
        os.replace(str(tmp), str(path))
        if mode is not None:
            chmod_private(path, mode)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, obj: Any, mode: Optional[int] = None) -> None:
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(Path(path), data, mode=mode)


def read_json(path: Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _probe_writable(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".hive-write-", suffix=".tmp", dir=str(directory))
    try:
        os.write(fd, b"ok")
        os.fsync(fd)
    finally:
        os.close(fd)
        try:
            os.unlink(name)
        except OSError:
            pass


def resolve_data_dir(root: Path, explicit: Optional[str] = None,
                     log: Optional[Callable[[str], None]] = None) -> Path:
    """默认 data/hive；不可写则回退 hive_data/ 并中文提示。"""
    root = Path(root).resolve()
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            p = root / p
        _probe_writable(p)
        return p

    preferred = root / "data" / "hive"
    try:
        _probe_writable(preferred)
        return preferred
    except Exception as exc:
        fallback = root / "hive_data"
        _probe_writable(fallback)
        msg = f"[hive] data/hive 不可写（{type(exc).__name__}），已回退到 hive_data/"
        if log:
            log(msg)
        else:
            try:
                import sys
                print(msg, file=sys.stderr, flush=True)
            except Exception:
                pass
        return fallback


class CounterStore:
    """持久递增计数器。先落盘再返回，启动取 main/bak 的最大值。"""

    def __init__(self, data_dir: Path, node_id: str = "", log: Optional[Callable[[str], None]] = None):
        self.data_dir = Path(data_dir)
        self.main_path = self.data_dir / "counter.json"
        self.bak_path = self.data_dir / "counter.json.bak"
        self.node_id = node_id
        self.log = log or (lambda _m: None)
        self._lock = threading.RLock()
        self._counter = self._load_initial()

    def _read_one(self, path: Path) -> Optional[int]:
        if not path.exists():
            return None
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, int) and not isinstance(obj, bool) and obj >= 0:
                return obj
            if isinstance(obj, dict):
                val = obj.get("counter")
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    return val
        except Exception:
            pass
        return None

    def _load_initial(self) -> int:
        main = self._read_one(self.main_path)
        bak = self._read_one(self.bak_path)
        if main is None and bak is None:
            if self.main_path.exists() or self.bak_path.exists():
                raise RuntimeError("counter.json 损坏，拒绝归零复用旧 counter")
            return 0
        vals = [v for v in (main, bak) if v is not None]
        return max(vals) if vals else 0

    @property
    def current(self) -> int:
        with self._lock:
            return self._counter

    def next(self) -> int:
        with self._lock:
            new_value = self._counter + 1
            payload = {"counter": new_value, "node_id": self.node_id, "updated_at": now_ms()}
            # 先把新 counter 持久化到主文件和备份，再交给调用方签名。
            atomic_write_json(self.main_path, payload)
            try:
                atomic_write_json(self.bak_path, payload)
            except OSError:
                pass
            self._counter = new_value
            return new_value


class TrustStore:
    SIMPLE_PUBLIC_FIELDS = (
        "node_id", "name", "key_fingerprint", "trust_status",
        "paired_at", "key_version", "revoked_at",
    )

    def __init__(self, data_dir: Path, log: Optional[Callable[[str], None]] = None):
        self.dir = Path(data_dir) / "trust"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log = log or (lambda _m: None)
        self._lock = threading.RLock()
        self._records: Dict[str, Dict[str, Any]] = {}
        self._load_all()

    @staticmethod
    def _valid_node_id(node_id: Any) -> bool:
        return isinstance(node_id, str) and len(node_id) == 36 and "/" not in node_id and "\\" not in node_id and ".." not in node_id

    def _path(self, node_id: str) -> Path:
        if not self._valid_node_id(node_id):
            raise ValueError("invalid node_id")
        return self.dir / f"{node_id}.json"

    def _load_all(self) -> None:
        for p in sorted(self.dir.glob("*.json")):
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                self.log(f"[hive] 忽略损坏的信任记录: {p.name}")
                continue
            if not isinstance(obj, dict):
                continue
            nid = obj.get("peer_node_id") or obj.get("node_id") or p.stem
            if not self._valid_node_id(nid):
                continue
            obj["peer_node_id"] = nid
            obj.setdefault("trust_status", "revoked")
            obj.setdefault("allowed_ops", [])
            obj.setdefault("revoked_at", None)
            obj.setdefault("note", "")
            self._records[nid] = obj

    def get(self, node_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._records.get(node_id)
            return dict(rec) if rec else None

    def is_trusted(self, node_id: str) -> bool:
        rec = self.get(node_id)
        return bool(rec and rec.get("trust_status") == "trusted")

    def list_records(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for _, v in sorted(self._records.items())]

    def list_trusted(self) -> List[Dict[str, Any]]:
        return [r for r in self.list_records() if r.get("trust_status") == "trusted"]

    def find_trusted_by_fingerprint(self, fingerprint: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for rec in self._records.values():
                if rec.get("trust_status") == "trusted" and rec.get("key_fingerprint") == fingerprint:
                    return dict(rec)
        return None

    def trusted_cert_pems(self) -> List[str]:
        pems = []
        for rec in self.list_trusted():
            pem = rec.get("peer_certificate_pem")
            if isinstance(pem, str) and "BEGIN CERTIFICATE" in pem:
                pems.append(pem.strip() + "\n")
        return pems

    def upsert_trusted(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        nid = rec.get("peer_node_id") or rec.get("node_id")
        if not self._valid_node_id(nid):
            raise ValueError("invalid node_id")
        out = {
            "peer_node_id": nid,
            "peer_identity_public_key": rec.get("peer_identity_public_key", ""),
            "key_fingerprint": rec.get("key_fingerprint", ""),
            "trust_status": "trusted",
            "paired_at": int(rec.get("paired_at") or now_ms()),
            "key_version": int(rec.get("key_version") or 1),
            "allowed_ops": [],
            "revoked_at": None,
            "note": rec.get("note", ""),
            "peer_name": rec.get("peer_name", rec.get("name", "")),
            "peer_certificate_pem": rec.get("peer_certificate_pem", ""),
            "peer_address": rec.get("peer_address", ""),
            "peer_port": rec.get("peer_port"),
            "updated_at": now_ms(),
        }
        with self._lock:
            atomic_write_json(self._path(nid), out)
            self._records[nid] = out
        return dict(out)

    def update_hints(self, node_id: str, address: Optional[str] = None,
                     port: Optional[int] = None, name: Optional[str] = None) -> None:
        with self._lock:
            rec = self._records.get(node_id)
            if not rec:
                return
            changed = False
            if address and rec.get("peer_address") != address:
                rec["peer_address"] = address
                changed = True
            if port and rec.get("peer_port") != int(port):
                rec["peer_port"] = int(port)
                changed = True
            if name and rec.get("peer_name") != name:
                rec["peer_name"] = name
                changed = True
            if changed:
                rec["updated_at"] = now_ms()
                atomic_write_json(self._path(node_id), rec)

    def mark_revoked(self, node_id: str, reason: str = "", revoked_at: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._records.get(node_id)
            if not rec:
                return None
            rec = dict(rec)
            rec["trust_status"] = "revoked"
            rec["revoked_at"] = int(revoked_at if revoked_at is not None else now_ms())
            rec["note"] = reason or rec.get("note", "")
            rec["updated_at"] = now_ms()
            atomic_write_json(self._path(node_id), rec)
            self._records[node_id] = rec
            return dict(rec)

    def to_api_list(self) -> List[Dict[str, Any]]:
        out = []
        for rec in self.list_records():
            out.append({
                "node_id": rec.get("peer_node_id"),
                "name": rec.get("peer_name", ""),
                "key_fingerprint": rec.get("key_fingerprint", ""),
                "trust_status": rec.get("trust_status", "revoked"),
                "paired_at": rec.get("paired_at"),
                "key_version": rec.get("key_version", 1),
                "revoked_at": rec.get("revoked_at"),
            })
        return out


class NodeStore:
    """节点表本地视图（nodes.json）。"""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "nodes.json"
        self._lock = threading.RLock()
        self.rows: Dict[str, Dict[str, Any]] = {}
        obj = read_json(self.path, default={"rows": {}})
        if isinstance(obj, dict) and isinstance(obj.get("rows"), dict):
            for nid, row in obj["rows"].items():
                if isinstance(nid, str) and isinstance(row, dict):
                    self.rows[nid] = row

    def get(self, node_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.rows.get(node_id)
            return dict(row) if row else None

    def all_rows(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in self.rows.values()]

    def put(self, node_id: str, row: Dict[str, Any]) -> None:
        with self._lock:
            self.rows[node_id] = dict(row)
            self._save_locked()

    def update(self, node_id: str, **changes: Any) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.rows.get(node_id)
            if row is None:
                return None
            row = dict(row)
            row.update(changes)
            self.rows[node_id] = row
            self._save_locked()
            return dict(row)

    def _save_locked(self) -> None:
        atomic_write_json(self.path, {"rows": self.rows, "updated_at": now_ms()})


class AuditLog:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "audit.log"
        self._lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> None:
        payload = {"ts": now_ms(), "event": str(event)}
        for k, v in fields.items():
            if k.lower() in ("private_key", "key_pem", "code", "pair_code", "token"):
                continue
            payload[k] = v
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                pass