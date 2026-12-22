# -*- coding: utf-8 -*-
"""手机网关：面板 :8099 + 手机推送 :8930 + 后台发现/拉取。"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .brief import build_brief
from .client import MuClient, MuError
from .config import CONFIG_PATH, ROOT, PhoneConfig, load_config, validate_stranger_update
from .discovery import Discovery
from .ingest import PhoneIngestor, load_name_map
from .store import PhoneStore
from .stranger import StrangerAlerter
from .web import GatewayHandler, GatewayHTTPServer, friendly_error

CODE_HINT = (
    "手机上那个 6 位配对码还没填：MU → 互联 → 打开共享，把码填进 "
    "config/phone.json 的 phone.code（填完点面板上的「重新读取配置」）"
)
PAIR_COOLDOWN_SEC = 30.0  # 配对失败后的冷却时间（秒）


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def _link_from_cfg(cfg: PhoneConfig) -> dict[str, Any]:
    return {
        "host": str(cfg.phone.host or "").strip(),
        "port": int(cfg.phone.port or 8899),
        "code": str(cfg.phone.code or "").strip(),
        "token": str(cfg.phone.token or "").strip(),
    }


def _share_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "on", "是", "开"):
            return True
        if s in ("0", "false", "no", "off", "否", "关", ""):
            return False
    return bool(value)


def _write_stranger_config(target: Path, new_stranger: dict[str, Any]) -> None:
    """原子写回 stranger 段；保留其它键、原文件行尾、结尾换行与 BOM。"""
    bom = False
    eol = "\r\n" if target.name == "phone.json" else "\n"
    trailing = False
    if target.is_file():
        raw = target.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            text = raw.decode("utf-8-sig")
        except Exception as exc:
            raise ValueError(f"{target} 不是 UTF-8：{exc}") from exc
        has_crlf = b"\r\n" in raw
        has_bare_lf = raw.count(b"\n") > raw.count(b"\r\n")
        eol = "\r\n" if has_crlf and not has_bare_lf else "\n"
        trailing = raw.endswith(b"\n")
        try:
            data = json.loads(text)
        except Exception as exc:
            raise ValueError(f"{target} 不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{target} 顶层不是 JSON 对象")
    else:
        data = {}
    data["stranger"] = dict(new_stranger)
    out = json.dumps(data, ensure_ascii=False, indent=2)
    out = out.replace("\r\n", "\n").replace("\n", eol)
    if trailing:
        out += eol
    payload = out.encode("utf-8")
    if bom:
        payload = b"\xef\xbb\xbf" + payload
    tmp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(payload)
        os.replace(tmp, target)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise


class PhoneGateway:
    def __init__(self, cfg: PhoneConfig | None = None,
                 data_dir: str | Path | None = None,
                 listen_port: int | None = None,
                 push_port: int | None = None):
        self.cfg = cfg or load_config()
        self.data_dir = Path(data_dir) if data_dir else (ROOT / "data" / "phone")
        self._dir_note = ""
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            # 某些环境（只读保护、权限策略）下建不了 data/phone：
            # 不退赛，换个写得到的目录继续跑，并把原因讲清楚。
            fallback = ROOT / "phone_data"
            try:
                fallback.mkdir(parents=True, exist_ok=True)
            except Exception:
                raise RuntimeError(
                    f"数据目录建不出来（{type(exc).__name__}）：{self.data_dir}；"
                    f"备用目录也不行：{fallback}。"
                    f"请检查目录权限，或用 --data-dir 指到一个能写的位置") from exc
            print(f"[手机网关] 提示：{self.data_dir} 建不出来（{type(exc).__name__}），"
                  f"改用 {fallback}")
            self.data_dir = fallback
            self._dir_note = f"数据目录被换成 {fallback}（原目录建不出来）"
        self.store = PhoneStore(self.data_dir)
        self.name_map = load_name_map(ROOT / "data" / "profiles" / "profiles.db")
        self.ingestor = PhoneIngestor(self.store, self.name_map)
        self.stranger = StrangerAlerter(
            self.cfg.stranger,
            data_dir=self.data_dir,
            template_path=ROOT / "config" / "prompts" / "stranger.md",
        )

        self._listen_port_override = listen_port
        self._push_port_override = push_port
        self.panel_port = int(listen_port if listen_port is not None else self.cfg.port)
        self.push_listen_port = int(push_port if push_port is not None else self.cfg.push_port)

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._server_panel: GatewayHTTPServer | None = None
        self._server_push: GatewayHTTPServer | None = None
        self._threads: list[threading.Thread] = []
        self._poller_thread: threading.Thread | None = None
        self._discovery: Discovery | None = None

        self._client: MuClient | None = None
        self._endpoint: tuple[str, int] | None = None
        self._node_name = ""
        self._node_caps: dict[str, Any] = {}
        self._announce_seen = 0.0
        self._hello_ok = 0.0
        self._ai_state: dict[str, Any] = {}
        self._ai_fetched_at = 0.0
        self._last_error: str | None = None
        self._last_error_logged = ""
        self._last_error_log_ts = 0.0
        self._last_cursor_reset_log = 0.0

        self._link: dict[str, Any] = _link_from_cfg(self.cfg)
        self._link_path = self.data_dir / "phone_link.json"
        self._link_io_lock = threading.Lock()
        self._stranger_cfg_lock = threading.Lock()
        self._share_on: bool | None = None
        self._auth_failed = False
        self._pair_cooldown_until = 0.0
        self._pair_inflight = False
        self._pair_epoch = 0  # 收到新配置/新 status 时自增，防止旧配对失败误设冷却
        self._load_link()

        self._counters = {
            "received_pushed": 0,
            "pulled": 0,
            "duplicates": 0,
        }

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> "PhoneGateway":
        panel_addr = (self.cfg.listen,
                      int(self._listen_port_override if self._listen_port_override is not None
                          else self.cfg.port))
        push_addr = ("0.0.0.0",
                     int(self._push_port_override if self._push_port_override is not None
                         else self.cfg.push_port))
        try:
            self._server_panel = GatewayHTTPServer(panel_addr, GatewayHandler, self, "panel")
        except OSError as exc:
            raise RuntimeError(f"面板端口 {panel_addr[1]} 起不来：{exc}") from exc
        try:
            self._server_push = GatewayHTTPServer(push_addr, GatewayHandler, self, "push")
        except OSError as exc:
            self._server_panel.server_close()
            self._server_panel = None
            raise RuntimeError(f"手机推送端口 {push_addr[1]} 起不来：{exc}") from exc

        self.panel_port = int(self._server_panel.server_address[1])
        self.push_listen_port = int(self._server_push.server_address[1])

        if self.cfg.discover:
            self._discovery = Discovery(on_announce=self._on_announce)
            self._discovery.start()

        self._poller_thread = threading.Thread(target=self._poll_loop, name="Phone-Poller",
                                              daemon=True)
        self._poller_thread.start()

        for name, server in (("Phone-Panel", self._server_panel),
                             ("Phone-Push", self._server_push)):
            th = threading.Thread(target=server.serve_forever, name=name, daemon=True)
            th.start()
            self._threads.append(th)
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._discovery is not None:
            try:
                self._discovery.stop()
            except Exception:
                pass
            self._discovery = None
        for server in (self._server_panel, self._server_push):
            if server is not None:
                try:
                    server.shutdown()
                except Exception:
                    pass
                try:
                    server.server_close()
                except Exception:
                    pass
        for th in self._threads:
            try:
                th.join(timeout=2.0)
            except Exception:
                pass
        if self._poller_thread is not None:
            try:
                self._poller_thread.join(timeout=2.0)
            except Exception:
                pass
        self._threads.clear()
        self._poller_thread = None
        self._server_panel = None
        self._server_push = None

    # ------------------------------------------------------------------
    # 配置 / 计数
    # ------------------------------------------------------------------
    def reload_config(self) -> dict[str, Any]:
        old = self.cfg
        new = load_config(old.source_path or None)
        restart_required = (
            new.listen != old.listen
            or int(new.port) != int(old.port)
            or int(new.push_port) != int(old.push_port)
            or bool(new.discover) != bool(old.discover)
        )
        old_phone = (old.phone.host, int(old.phone.port), old.phone.code, old.phone.token)
        new_phone = (new.phone.host, int(new.phone.port), new.phone.code, new.phone.token)
        phone_changed = new_phone != old_phone
        with self._lock:
            self.cfg = new
            self.name_map = load_name_map(ROOT / "data" / "profiles" / "profiles.db")
            self.ingestor.set_name_map(self.name_map)
            self.stranger.update_config(new.stranger)
            if phone_changed:
                self._link = _link_from_cfg(new)
                self._client = None
                self._endpoint = None
                self._auth_failed = False
                self._pair_cooldown_until = 0.0
                self._pair_epoch += 1
        if phone_changed:
            self._save_link()
        msg = ("配置已读取；监听端口/自动发现开关改了，需要重启网关才生效"
               if restart_required else "配置已重新读取")
        print(f"[手机网关] {msg}")
        return {
            "ok": True,
            "restart_required": restart_required,
            "message": msg,
            "config": self._public_config(),
        }

    def _public_config(self) -> dict[str, Any]:
        data = self.cfg.to_public_dict()
        data["panel_port_actual"] = self.panel_port
        data["push_port_actual"] = self.push_listen_port
        return data

    def counters(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counters)

    def _add_counter(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._counters[key] = int(self._counters.get(key, 0)) + int(n)

    def _count_whitelist(self) -> dict[str, int]:
        out = {"faces": 0, "voices": 0}
        for key, filename in (("faces", "face_whitelist.json"),
                              ("voices", "voice_whitelist.json")):
            path = self.data_dir / filename
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_bytes().decode("utf-8-sig"))
                if isinstance(data, list):
                    out[key] = len(data)
            except Exception:
                out[key] = 0
        return out

    def _set_error(self, message: str) -> None:
        message = str(message or "").strip()
        now = time.time()
        with self._lock:
            self._last_error = message
            should_log = (message != self._last_error_logged
                          or now - self._last_error_log_ts >= 60.0)
            if should_log:
                self._last_error_logged = message
                self._last_error_log_ts = now
        if should_log and message:
            print(f"{_ts()} [手机网关] {message}")

    def _clear_error(self) -> None:
        with self._lock:
            had = bool(self._last_error)
            self._last_error = None
            self._last_error_logged = ""
        if had:
            print(f"{_ts()} [手机网关] 已恢复：手机在线")

    def _load_link(self) -> None:
        path = self._link_path
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_bytes().decode("utf-8-sig"))
        except Exception as exc:
            print(f"{_ts()} [手机网关] 连接信息 {path.name} 读不了"
                  f"（{type(exc).__name__}），先用配置里的地址/配对码")
            return
        if not isinstance(raw, dict):
            print(f"{_ts()} [手机网关] 连接信息 {path.name} 格式不对，先用配置里的地址/配对码")
            return
        with self._lock:
            for key in ("host", "code", "token"):
                if key in raw and raw[key] is not None:
                    self._link[key] = str(raw[key] or "").strip()
            if "port" in raw and raw["port"] is not None:
                try:
                    port = int(raw["port"])
                except Exception:
                    port = 0
                if 1 <= port <= 65535:
                    self._link["port"] = port

    def _save_link(self) -> bool:
        with self._lock:
            data = {
                "host": str(self._link.get("host") or ""),
                "port": int(self._link.get("port") or 8899),
                "code": str(self._link.get("code") or ""),
                "token": str(self._link.get("token") or ""),
            }
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        with self._link_io_lock:
            try:
                self._link_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._link_path.with_name(self._link_path.name + ".tmp")
                tmp.write_bytes(payload)
                tmp.replace(self._link_path)
            except Exception as exc:
                print(f"{_ts()} [手机网关] 保存 {self._link_path.name} 失败："
                      f"{type(exc).__name__}: {exc}")
                return False
        return True

    def _link_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "host": str(self._link.get("host") or "").strip(),
                "port": int(self._link.get("port") or 8899),
                "code": str(self._link.get("code") or "").strip(),
                "token": str(self._link.get("token") or "").strip(),
            }

    def _auth_ready(self) -> bool:
        with self._lock:
            return bool(str(self._link.get("code") or "").strip()
                        or str(self._link.get("token") or "").strip())

    def _has_code(self) -> bool:
        with self._lock:
            return bool(str(self._link.get("code") or "").strip())

    # ------------------------------------------------------------------
    # 发现 / 端点
    # ------------------------------------------------------------------
    def _on_announce(self, node: dict[str, Any], host: str) -> None:
        now = time.time()
        with self._lock:
            self._announce_seen = now
            self._node_name = str(node.get("name") or self._node_name)
            ai = node.get("ai")
            if isinstance(ai, dict) and ai:
                caps = dict(self._node_caps)
                caps["ai"] = ai
                self._node_caps = caps
            if not self.cfg.phone.host:
                new_ep = (host, int(node.get("port") or 8899))
                if new_ep != self._endpoint:
                    self._endpoint = new_ep
                    self._client = None
                    print(f"{_ts()} [手机网关] 发现手机 "
                          f"{node.get('name') or ''} @ {host}:{new_ep[1]}")

    def _candidate_endpoints(self) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        with self._lock:
            link_host = str(self._link.get("host") or "").strip()
            try:
                link_port = int(self._link.get("port") or 8899)
            except Exception:
                link_port = 8899
            current = self._endpoint
        if link_host:
            out.append((link_host, link_port))
        if self._discovery is not None:
            best = self._discovery.best()
            if best:
                out.append((str(best.get("host") or ""), int(best.get("port") or 8899)))
        if current:
            out.append(current)
        seen: set[tuple[str, int]] = set()
        uniq: list[tuple[str, int]] = []
        for host, port in out:
            host = (host or "").strip()
            if not host or port <= 0:
                continue
            key = (host, int(port))
            if key in seen:
                continue
            seen.add(key)
            uniq.append(key)
        return uniq

    def _make_client(self, host: str, port: int) -> MuClient:
        with self._lock:
            code = str(self._link.get("code") or "")
            token = str(self._link.get("token") or "")
        return MuClient(host, port, code=code, token=token, timeout=2.0)

    def _ensure_client(self) -> bool:
        candidates = self._candidate_endpoints()
        if not candidates:
            return False
        with self._lock:
            current = self._endpoint
        ordered = candidates
        if current in candidates:
            ordered = [current] + [x for x in candidates if x != current]
        last_exc: Exception | None = None
        for host, port in ordered:
            probe = self._make_client(host, port)
            try:
                hello = probe.hello(timeout=1.2)
            except Exception as exc:
                last_exc = exc
                continue
            with self._lock:
                self._endpoint = (host, port)
                self._client = probe
                self._hello_ok = time.time()
                self._node_caps = hello.get("caps") if isinstance(hello.get("caps"), dict) else {}
                self._node_name = str(hello.get("name") or self._node_name or "目-MU 手机")
                in_pair_cooldown = time.time() < self._pair_cooldown_until
            # 配对冷却期间别把错误清掉，否则 _set_error 的节流会被冲掉、每轮刷屏
            if not in_pair_cooldown:
                self._clear_error()
            return True
        if last_exc is not None:
            self._set_error(friendly_error(last_exc))
        return False

    def _auth_error(self, exc: Exception) -> bool:
        if not isinstance(exc, MuError):
            return False
        msg = str(exc)
        return ("401" in msg) or ("403" in msg)

    def _try_pair(self) -> bool:
        """用 _link 里的地址和配对码换 token；成功写回 phone_link.json。

        配对失败后进入 PAIR_COOLDOWN_SEC 冷却：冷却期内直接返回，不请求手机；
        收到新的 POST /status（share:true）、配对成功或配置重读时清掉冷却。
        """
        with self._lock:
            if self._pair_inflight:
                return False
            if time.time() < self._pair_cooldown_until:
                return False
            host = str(self._link.get("host") or "").strip()
            try:
                port = int(self._link.get("port") or 8899)
            except Exception:
                port = 8899
            code = str(self._link.get("code") or "").strip()
            if not host or not code:
                return False
            self._pair_inflight = True
            epoch = self._pair_epoch
        probe = MuClient(host, port, code=code, token="", timeout=3.0)
        try:
            token = probe.pair("assistant-pc", "Assistant", timeout=3.0)
        except Exception as exc:
            with self._lock:
                self._pair_inflight = False
                if self._pair_epoch == epoch:
                    self._pair_cooldown_until = time.time() + PAIR_COOLDOWN_SEC
            print(f"{_ts()} [手机网关] 自动配对失败：{friendly_error(exc)}"
                  f"（{int(PAIR_COOLDOWN_SEC)} 秒内不再重试）")
            return False
        with self._lock:
            self._pair_inflight = False
            self._link["token"] = token
            self._auth_failed = False
            self._pair_cooldown_until = 0.0
            if self._endpoint is not None:
                ep_host, ep_port = self._endpoint
                self._client = MuClient(ep_host, ep_port,
                                        code=str(self._link.get("code") or ""),
                                        token=token, timeout=2.0)
        self._save_link()
        print(f"{_ts()} [手机网关] 已自动配对并保存 token（{host}:{port}）")
        return True

    def _call_with_reauth(self, call):
        """call(client) -> data；遇 401/403 且有配对码时自动重新配对一次再重试。"""
        with self._lock:
            client = self._client
        if client is None:
            raise MuError("手机不在线")
        try:
            return call(client)
        except MuError as exc:
            if not (self._auth_error(exc) and self._has_code()):
                raise
            with self._lock:
                self._auth_failed = True
            if not self._try_pair():
                raise
            with self._lock:
                client = self._client
            if client is None:
                if not self._ensure_client():
                    raise MuError("自动配对后连不上手机")
                with self._lock:
                    client = self._client
            if client is None:
                raise MuError("自动配对后手机不在线")
            return call(client)

    # ------------------------------------------------------------------
    # 后台拉取
    # ------------------------------------------------------------------
    def _poll_loop(self) -> None:
        next_ai = 0.0
        next_recent = 0.0
        while not self._stop.is_set():
            now = time.time()
            if now >= next_ai:
                try:
                    self._poll_ai_once()
                except Exception as exc:
                    self._set_error(f"拉当前结论失败：{friendly_error(exc)}")
                next_ai = now + max(0.2, float(self.cfg.poll_ai_sec))
            if now >= next_recent:
                try:
                    self._poll_recent_once()
                except Exception as exc:
                    self._set_error(f"拉增量结果失败：{friendly_error(exc)}")
                next_recent = now + max(0.2, float(self.cfg.poll_recent_sec))
            self._stop.wait(0.2)

    def _poll_ai_once(self) -> None:
        if self._stop.is_set():
            return
        with self._lock:
            if self._share_on is False:
                return
            auth_ready = bool(str(self._link.get("code") or "").strip()
                              or str(self._link.get("token") or "").strip())
        if not self._ensure_client():
            return
        with self._lock:
            client = self._client
        if client is None or not auth_ready:
            return
        try:
            data = self._call_with_reauth(lambda c: c.ai(timeout=2.0))
        except Exception as exc:
            self._set_error(friendly_error(exc))
            return
        with self._lock:
            self._ai_state = dict(data) if isinstance(data, dict) else {}
            self._ai_fetched_at = time.time()
            self._hello_ok = time.time()
            self._auth_failed = False
        self._clear_error()

    def _poll_recent_once(self) -> None:
        if self._stop.is_set():
            return
        with self._lock:
            if self._share_on is False:
                return
            auth_ready = bool(str(self._link.get("code") or "").strip()
                              or str(self._link.get("token") or "").strip())
        if not self._ensure_client():
            return
        with self._lock:
            client = self._client
        if client is None or not auth_ready:
            return
        since = self.store.get_cursor()
        try:
            data = self._call_with_reauth(lambda c: c.recent(since, timeout=2.5))
        except Exception as exc:
            self._set_error(friendly_error(exc))
            return
        try:
            latest = int(data.get("latest") if data.get("latest") is not None else since)
        except Exception:
            latest = since
        if latest < since:
            # 手机 app 重启/发件箱被清后 seq 会从 1 重来。不能把新数据当旧的丢掉。
            self.store.set_cursor(0)
            now = time.time()
            with self._lock:
                should_log = now - self._last_cursor_reset_log >= 60.0
                if should_log:
                    self._last_cursor_reset_log = now
            if should_log:
                print(f"{_ts()} [手机网关] 手机序号归零"
                      f"（latest={latest} < since={since}），游标重置为 0 重新拉")
            try:
                data = self._call_with_reauth(lambda c: c.recent(0, timeout=2.5))
                latest = int(data.get("latest") or 0)
            except Exception as exc:
                self._set_error(friendly_error(exc))
                return
        items = data.get("items")
        results = self.ingestor.ingest_payload(
            items if isinstance(items, list) else [], source="pull")
        if results:
            self._add_counter("pulled", len(results))
            self._add_counter("duplicates", sum(1 for r in results if r.duplicate))
        self._notify_stranger(results)
        self.store.set_cursor(max(0, latest))
        with self._lock:
            self._hello_ok = time.time()
            self._auth_failed = False
        self._clear_error()

    # ------------------------------------------------------------------
    # 对外状态 / 推送入库 / 画面
    # ------------------------------------------------------------------
    def node_state(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            endpoint = self._endpoint
            name = self._node_name or "目-MU 手机"
            caps = dict(self._node_caps or {})
            announce_age = (now - self._announce_seen) if self._announce_seen else None
            hello_age = (now - self._hello_ok) if self._hello_ok else None
            poll_window = max(15.0, float(self.cfg.poll_ai_sec) * 3.0)
            share_on = self._share_on
            online = bool(
                share_on is not False
                and (
                    (announce_age is not None and announce_age <= 15.0)
                    or (hello_age is not None and hello_age <= poll_window)
                )
            )
            if endpoint:
                host, port = endpoint
            else:
                host = str(self._link.get("host") or "")
                try:
                    port = int(self._link.get("port") or 0)
                except Exception:
                    port = 0
        return {
            "online": online,
            "share_on": share_on,
            "host": host or "",
            "port": int(port or 0),
            "name": name,
            "caps": caps,
            "announce_age_sec": round(announce_age, 1) if announce_age is not None else None,
            "hello_age_sec": round(hello_age, 1) if hello_age is not None else None,
        }

    def state(self) -> dict[str, Any]:
        needs_code = not self._auth_ready()
        with self._lock:
            ai = dict(self._ai_state) if self._ai_state else None
            ai_fetched = self._ai_fetched_at
            last_error = self._last_error
        return {
            "ok": True,
            "ts": time.time(),
            "node": self.node_state(),
            "ai": ai,
            "ai_fetched_at": ai_fetched or None,
            "recent": self.store.recent(20),
            "whitelist": self._count_whitelist(),
            "counters": self.counters(),
            "last_error": last_error,
            "needs_code": needs_code,
            "hint": CODE_HINT if needs_code else "",
            "config": self._public_config(),
            "stranger": self.stranger.state(),
        }

    def brief_text(self) -> str:
        with self._lock:
            window_hours = self.cfg.context_float("window_hours", 12.0)
            max_items = self.cfg.context_int("max_items", 6)
        return build_brief(
            self.store.recent(200),
            window_hours=window_hours,
            max_items=max_items,
            resolver=self.ingestor.map_name,
        )

    def snapshot_jpg(self) -> bytes:
        if not self._ensure_client():
            raise MuError("手机不在线，取不到实时画面")
        with self._lock:
            client = self._client
        if client is None:
            raise MuError("手机不在线，取不到实时画面")
        try:
            return client.live_jpg(timeout=1.5)
        except Exception as exc:
            raise MuError(friendly_error(exc)) from exc

    def ingest_push(self, payload: Any) -> dict[str, Any]:
        results = self.ingestor.ingest_payload(payload, source="push")
        if not results:
            return {"ok": False, "error": "没有可入库的记录", "count": 0,
                    "duplicate": False}
        self._add_counter("received_pushed", len(results))
        dup_count = sum(1 for r in results if r.duplicate)
        self._add_counter("duplicates", dup_count)
        all_dup = dup_count == len(results)
        with self._lock:
            self._hello_ok = max(self._hello_ok, time.time())
        self._notify_stranger(results)
        return {
            "ok": True,
            "duplicate": bool(all_dup),
            "count": len(results),
            "duplicates": int(dup_count),
        }

    def _notify_stranger(self, results: list[Any]) -> None:
        """把同一批入库结果交给陌生人提醒；任何异常都不影响网关主流程。"""
        try:
            self.stranger.on_items(results)
        except Exception as exc:
            print(f"{_ts()} [手机网关] 陌生人提醒处理失败（不影响其它功能）："
                  f"{type(exc).__name__}: {exc}")

    def update_stranger_cfg(self, patch: Any) -> dict[str, Any]:
        """POST /stranger：校验 → 原子写回配置 → 就地热更新（不调 reload_config）。"""
        with self._stranger_cfg_lock:
            current = dict(self.cfg.stranger or {})
            new_stranger = validate_stranger_update(patch, current)
            target = Path(self.cfg.source_path) if self.cfg.source_path else CONFIG_PATH
            try:
                _write_stranger_config(target, new_stranger)
            except Exception as exc:
                raise RuntimeError(f"写回配置失败（{target}）：{exc}") from exc
            with self._lock:
                self.cfg.stranger = dict(new_stranger)
            self.stranger.update_config(new_stranger)
        return {"ok": True, "stranger": self.stranger.state()}

    def ingest_status(self, payload: Any, remote_host: str) -> dict[str, Any]:
        """接住 MU v2.2 的 /status 上报：自动对齐地址、自动配对、记住 token。"""
        if not isinstance(payload, dict) or payload.get("t") != "mu-status":
            return {"ok": False, "error": "不是 mu-status"}
        share_on = _share_flag(payload.get("share"))
        remote = (remote_host or "").strip()
        if not share_on:
            with self._lock:
                self._share_on = False
                self._endpoint = None
                self._client = None
                self._last_error = None
                self._last_error_logged = ""
            self._save_link()
            print(f"{_ts()} [手机网关] 手机共享已关闭，暂停后台拉取")
            return {"ok": True, "share": False}
        with self._lock:
            if remote:
                self._link["host"] = remote
            if "port" in payload and payload.get("port") not in (None, ""):
                try:
                    port = int(payload.get("port"))
                except Exception:
                    port = 0
                if 1 <= port <= 65535:
                    self._link["port"] = port
            if "code" in payload and payload.get("code") is not None:
                self._link["code"] = str(payload.get("code") or "").strip()
            name = str(payload.get("name") or "").strip()
            if name:
                self._node_name = name
            self._endpoint = None
            self._client = None
            self._share_on = True
            self._pair_cooldown_until = 0.0  # 收到新的 share:true 立即解除配对冷却
            self._pair_epoch += 1
            code = str(self._link.get("code") or "").strip()
            token = str(self._link.get("token") or "").strip()
            need_pair = bool(code) and (not token or self._auth_failed)
        paired = self._try_pair() if need_pair else bool(token)
        self._save_link()
        # 手机刚 POST 过来，说明现在能连上：立刻握手一次，让 /state 马上是在线态
        self._ensure_client()
        snapshot = self._link_snapshot()
        print(f"{_ts()} [手机网关] 收到共享状态：{snapshot['host']}:{snapshot['port']} "
              f"{'已配对' if paired else '未配对'}")
        return {
            "ok": True,
            "share": True,
            "paired": bool(paired),
            "host": snapshot["host"],
            "port": int(snapshot["port"]),
        }
