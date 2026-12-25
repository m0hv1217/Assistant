#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""USB 手机接入管理（电脑侧）。

链路：电脑 ── adb forward tcp:<本地> tcp:8935 ── 手机目-MU 2.10 AttachServer
（手机端只绑 127.0.0.1:8935，不暴露到局域网）。

本模块负责：
  - 解析 adb 路径（ATTACH_ADB → PATH → LOCALAPPDATA SDK → <ADB_DIR>）
  - list_devices() 解析 `adb devices -l`
  - connect(serial) / disconnect()：建立/清理 adb forward、唤起/关闭手机
    「USB 外接」模式（am start --es attach on|off）
  - 后台读 /attach/mic.pcm 写 10 秒环形缓冲；/api/attach/mic.pcm 的每个
    连接有独立读游标（新连接从当前写位置开始，落后太多跳帧并计数）
  - 读流 EOF/异常即时判掉线 + 每 2.5 秒 `adb devices` 兜底
  - fetch_camera_jpeg()：按需取手机摄像头当前帧（透传手机 503 的 JSON 错误）

只允许同时接入 1 台手机；所有 adb 子进程都带 timeout 与 Windows
CREATE_NO_WINDOW（避免刷新设备列表时闪黑窗）。
"""
from __future__ import annotations

import atexit
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import requests


ATTACH_PHONE_PORT = 8935
MU_ATTACH_COMPONENT = "com.mumu.collector/com.example.visualrecorder.MainActivity"

# 16 kHz 单声道 16-bit LE = 32000 字节/秒
BYTES_PER_SEC = 16000 * 2
RING_SECONDS = 10.0
RING_BYTES = int(RING_SECONDS * BYTES_PER_SEC)        # 320000
MAX_MIC_CHUNK = 6400                                  # 单次最多吐 200ms
HELLO_POLL_SEC = 0.5
HELLO_TIMEOUT_SEC = 9.0
WATCHDOG_INTERVAL_SEC = 2.5
ALIVE_WINDOW_SEC = 2.0

_LOOPBACK_PROXIES = {"http": None, "https": None}

_STALE_CLEAN_LOCK = threading.Lock()
_STALE_CLEAN_DONE = False


class AttachError(RuntimeError):
    """带中文提示的 USB 接入错误。"""


def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _no_window_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0))}
    return {}


def find_adb() -> str:
    """按固定顺序找 adb；找不到时抛中文 AttachError。"""
    env = (os.environ.get("ATTACH_ADB") or "").strip().strip('"')
    if env:
        p = Path(env)
        if p.is_file():
            return str(p)
    which = shutil.which("adb")
    if which:
        return which
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        p = Path(local) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
        if p.is_file():
            return str(p)
    p = Path(r"<ADB_DIR>\platform-tools\adb.exe")
    if p.is_file():
        return str(p)
    raise AttachError("找不到 adb（USB 连接工具）")


def _run_cmd(args: list, timeout: float) -> subprocess.CompletedProcess:
    """跑一个 adb 子进程：带超时、不弹黑窗、输出容错解码。"""
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_no_window_kwargs(),
        )
    except FileNotFoundError:
        raise AttachError("找不到 adb（USB 连接工具）")
    except subprocess.TimeoutExpired:
        raise AttachError(f"adb 命令超时（{int(timeout)} 秒）")
    except AttachError:
        raise
    except Exception as e:
        raise AttachError(f"adb 执行失败：{type(e).__name__}: {e}")


class MicCursor:
    """一个 /api/attach/mic.pcm 客户端在环形缓冲里的读游标。"""

    __slots__ = ("cid", "pos", "skipped_bytes", "skipped_chunks",
                 "created_at", "stop_event")

    def __init__(self, cid: int, pos: int, stop_event: threading.Event):
        self.cid = cid
        self.pos = pos
        self.skipped_bytes = 0
        self.skipped_chunks = 0
        self.created_at = time.time()
        self.stop_event = stop_event


class AttachManager:
    """USB 手机接入管理器（线程安全，进程内每个 WebUI 一个实例）。"""

    def __init__(self, cleanup_forwards: bool = True):
        self._op_lock = threading.RLock()
        self._lock = threading.RLock()

        self._connected = False
        self._serial = ""
        self._local_port = 0
        self._device_model = ""
        self._model = ""
        self._hello: dict = {}
        self._last_error = ""

        # 麦克风环形缓冲（写位置用 _mic_total 绝对计数）
        self._mic_ring = bytearray(RING_BYTES)
        self._mic_total = 0
        self._mic_last_at = 0.0
        self._mic_cursors: dict = {}
        self._next_cursor_id = 1

        self._camera_last_ok = 0.0
        self._hello_probe_ts = 0.0

        self._conn_stop: Optional[threading.Event] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._reader_resp = None

        self._log_ts: dict = {}

        # 推流测试探测通道（adb reverse tcp:9100 → 本机 WebUI 端口）
        self._probe_port: int = 0
        self._reverse_serials: set[str] = set()
        self._probe_start_lock = threading.Lock()
        self._reverse_lock = threading.Lock()
        self._probe_watcher_started = False

        atexit.register(self._atexit_cleanup)
        if cleanup_forwards:
            _cleanup_stale_forwards_once(self)

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def _log_throttled(self, key: str, msg: str, gap: float = 30.0) -> None:
        now = time.time()
        if now - float(self._log_ts.get(key, 0.0)) >= gap:
            self._log_ts[key] = now
            print(msg)

    # ------------------------------------------------------------------
    # adb 基础
    # ------------------------------------------------------------------
    def _adb(self) -> str:
        return find_adb()

    def _find_free_port(self) -> int:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name != "nt":
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                except OSError:
                    pass
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])
        finally:
            s.close()

    def _remove_forward(self, adb: str, local: int) -> None:
        if not local:
            return
        try:
            _run_cmd([adb, "forward", "--remove", f"tcp:{int(local)}"], timeout=5)
        except Exception as e:
            print(f"{_ts()} [Attach] 移除 forward tcp:{local} 失败（忽略）: {e}")

    def _am_attach(self, adb: str, serial: str, on: bool) -> str:
        """唤起/关闭手机目-MU 的 USB 外接模式（幂等）。"""
        cmd = [
            adb, "-s", serial, "shell", "am", "start", "-n",
            MU_ATTACH_COMPONENT, "--es", "attach", "on" if on else "off",
        ]
        r = _run_cmd(cmd, timeout=8)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        low = out.lower()
        if "unauthorized" in low:
            raise AttachError("手机未授权 USB 调试，请在手机上点「允许」后重试")
        if "offline" in low or "device not found" in low or "no devices" in low:
            raise AttachError("手机离线或已断开")
        if "error:" in out or "does not exist" in low or "activity class" in low:
            raise AttachError("手机上没有目-MU 或版本不对")
        if r.returncode != 0:
            raise AttachError(
                f"唤起手机外接模式失败：{out[:120] or 'adb 返回错误'}"
            )
        return out

    def _poll_hello(self, local: int, timeout: float) -> Optional[dict]:
        deadline = time.time() + float(timeout)
        url = f"http://127.0.0.1:{int(local)}/attach/hello"
        while True:
            try:
                r = requests.get(
                    url, timeout=(0.5, 1.0), proxies=_LOOPBACK_PROXIES
                )
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict) and data.get("ok") is True:
                        return data
            except Exception:
                pass
            remaining = deadline - time.time()
            if remaining <= HELLO_POLL_SEC:
                return None
            time.sleep(HELLO_POLL_SEC)

    # ------------------------------------------------------------------
    # 设备列表
    # ------------------------------------------------------------------
    def list_devices(self) -> list:
        """解析 `adb devices -l`（含 unauthorized/offline/emulator 标注）。"""
        adb = self._adb()
        r = _run_cmd([adb, "devices", "-l"], timeout=5)
        if r.returncode != 0:
            out = ((r.stderr or "") + (r.stdout or "")).strip()
            raise AttachError(f"列出 USB 设备失败：{out[:120] or 'adb 返回错误'}")
        devices = []
        for raw in (r.stdout or "").splitlines():
            line = raw.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial = parts[0]
            state = parts[1]
            fields = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    fields[k] = v
            if state == "no" and len(parts) >= 3 and parts[2] == "permissions":
                state = "no permissions"
            model = (fields.get("model") or "").replace("_", " ").strip() or serial
            emulator = (serial.startswith("emulator-")
                        or str(fields.get("device", "")).startswith("generic"))
            if state == "unauthorized":
                label = "未授权"
            elif state == "offline":
                label = "离线"
            elif state == "device":
                label = "模拟器" if emulator else "已连接"
            elif state == "no permissions":
                label = "无权限"
            else:
                label = state or "未知"
            devices.append({
                "serial": serial,
                "model": model,
                "state": state,
                "state_label": label,
                "emulator": bool(emulator),
                "product": str(fields.get("product", "")),
                "transport_id": str(fields.get("transport_id", "")),
            })
        return devices

    # ------------------------------------------------------------------
    # 接入 / 断开
    # ------------------------------------------------------------------
    @staticmethod
    def _pick_model(hello: dict, device_model: str, serial: str) -> str:
        m = str((hello or {}).get("model") or "").strip()
        if m:
            return m
        if device_model:
            return device_model
        return serial

    def is_connected(self) -> bool:
        with self._lock:
            if not self._connected:
                return False
            ev = self._conn_stop
            return bool(ev is not None and not ev.is_set())

    def local_port(self) -> int:
        """当前 adb forward 的本机端口；未接入/已断开返回 0。"""
        with self._lock:
            if not self._connected:
                return 0
            ev = self._conn_stop
            if ev is None or ev.is_set():
                return 0
            try:
                return int(self._local_port or 0)
            except Exception:
                return 0

    def connect(self, serial: str) -> dict:
        """接入一台 USB 手机：forward → 唤起 MU → 轮询 hello → 起读流线程。"""
        serial = str(serial or "").strip()
        if not serial:
            raise AttachError("缺少手机序列号（serial）")
        with self._op_lock:
            with self._lock:
                if self._connected and self._serial == serial:
                    return self.status()
                if self._connected:
                    raise AttachError("一次只能接入一台手机，请先断开当前设备")
                old_ev = self._conn_stop
                if old_ev is not None:
                    old_ev.set()
            self._join_old_threads()

            adb = self._adb()
            devices = self.list_devices()
            dev = None
            for d in devices:
                if d.get("serial") == serial:
                    dev = d
                    break
            if dev is None:
                self._log_throttled(
                    "no_device",
                    f"{_ts()} [Attach] 没找到手机 {serial}（USB 未连接或未开 USB 调试）",
                )
                raise AttachError("没找到这台手机（请确认 USB 已连接并开启 USB 调试）")
            state = str(dev.get("state") or "")
            if state == "unauthorized":
                raise AttachError("手机未授权 USB 调试，请在手机上点「允许」后重试")
            if state == "offline":
                raise AttachError("手机离线，请重新插拔 USB 线")
            if state != "device":
                raise AttachError(
                    f"手机状态异常（{dev.get('state_label') or state}），无法接入"
                )
            device_model = str(dev.get("model") or "").strip()

            local = self._find_free_port()
            fwd = _run_cmd(
                [adb, "-s", serial, "forward",
                 f"tcp:{local}", f"tcp:{ATTACH_PHONE_PORT}"],
                timeout=5,
            )
            fwd_out = ((fwd.stdout or "") + (fwd.stderr or "")).strip()
            if fwd.returncode != 0 or "cannot" in fwd_out.lower():
                self._remove_forward(adb, local)
                raise AttachError(
                    f"建立 USB 转发失败：{fwd_out[:120] or 'adb 返回错误'}"
                )

            try:
                try:
                    self._am_attach(adb, serial, True)
                except AttachError:
                    raise
                hello = self._poll_hello(local, HELLO_TIMEOUT_SEC)
                if hello is None:
                    self._log_throttled(
                        "hello_timeout",
                        f"{_ts()} [Attach] 手机 {serial} 在 {HELLO_TIMEOUT_SEC:.0f}s 内没有响应 /attach/hello",
                    )
                    raise AttachError(
                        "手机没有响应 USB 外接（请确认手机已解锁、已安装目-MU 2.10 并允许 USB 调试）"
                    )
            except Exception:
                self._remove_forward(adb, local)
                raise

            stop_ev = threading.Event()
            with self._lock:
                self._connected = True
                self._serial = serial
                self._local_port = local
                self._device_model = device_model
                self._hello = hello
                self._model = self._pick_model(hello, device_model, serial)
                self._last_error = ""
                self._mic_ring = bytearray(RING_BYTES)
                self._mic_total = 0
                self._mic_last_at = 0.0
                self._mic_cursors = {}
                self._camera_last_ok = 0.0
                self._hello_probe_ts = 0.0
                self._conn_stop = stop_ev
            self._start_reader(stop_ev, local)
            self._start_watchdog(stop_ev, serial)
            print(f"{_ts()} [Attach] 已接入 {self._model}（{serial}），"
                  f"本机转发 tcp:{local} → 手机 tcp:{ATTACH_PHONE_PORT}")
            try:
                self.ensure_reverse_probe(serial)
            except Exception:
                pass
            return self.status()

    def disconnect(self) -> None:
        """断开：停读流 → 清 forward → 曾 hello 成功才发 attach off。"""
        with self._op_lock:
            with self._lock:
                was_connected = self._connected
                had_hello = bool(self._hello)
                serial = self._serial
                local = self._local_port
                stop_ev = self._conn_stop
            if stop_ev is not None:
                stop_ev.set()
            with self._lock:
                for cur in self._mic_cursors.values():
                    cur.stop_event.set()
                resp = self._reader_resp
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            rt = self._reader_thread
            if rt is not None and rt.is_alive() and rt is not threading.current_thread():
                rt.join(timeout=1.5)

            adb = None
            try:
                adb = self._adb()
            except Exception:
                adb = None
            if adb and local:
                self._remove_forward(adb, local)
            if adb and serial and had_hello:
                try:
                    self._am_attach(adb, serial, False)
                except Exception as e:
                    print(f"{_ts()} [Attach] 关闭手机外接模式失败（忽略）: {e}")

            with self._lock:
                if self._conn_stop is stop_ev:
                    self._connected = False
                    self._serial = ""
                    self._local_port = 0
                    self._device_model = ""
                    self._model = ""
                    self._hello = {}
                    self._last_error = ""
                    self._mic_ring = bytearray(RING_BYTES)
                    self._mic_total = 0
                    self._mic_last_at = 0.0
                    self._mic_cursors = {}
                    self._camera_last_ok = 0.0
                    self._hello_probe_ts = 0.0
                    self._conn_stop = None
                    self._reader_thread = None
                    self._watchdog_thread = None
            if was_connected or had_hello:
                print(f"{_ts()} [Attach] 已断开 USB 接入")

    # ------------------------------------------------------------------
    # 掉线处理
    # ------------------------------------------------------------------
    def _join_old_threads(self) -> None:
        cur = threading.current_thread()
        for attr in ("_reader_thread", "_watchdog_thread"):
            t = getattr(self, attr, None)
            if t is not None and t.is_alive() and t is not cur:
                t.join(timeout=0.8)

    def _handle_link_lost(self, stop_ev: threading.Event, reason: str) -> None:
        with self._lock:
            if self._conn_stop is not stop_ev:
                return
            local = self._local_port
            self._connected = False
            self._serial = ""
            self._local_port = 0
            self._device_model = ""
            self._model = ""
            self._hello = {}
            self._hello_probe_ts = 0.0
            self._last_error = reason or "手机已断开（USB）"
            self._conn_stop = None
            stop_ev.set()
            for cur in self._mic_cursors.values():
                cur.stop_event.set()
            self._mic_cursors = {}
        if local:
            try:
                adb = find_adb()
                _run_cmd([adb, "forward", "--remove", f"tcp:{int(local)}"], timeout=5)
            except Exception:
                pass
        print(f"{_ts()} [Attach] 已断开：{reason}")

    # ------------------------------------------------------------------
    # 麦克风读流 + 环形缓冲
    # ------------------------------------------------------------------
    def _start_reader(self, stop_ev: threading.Event, local: int) -> None:
        t = threading.Thread(
            target=self._reader_loop,
            args=(stop_ev, local),
            daemon=True,
            name="AttachMicReader",
        )
        with self._lock:
            self._reader_thread = t
        t.start()

    def _reader_loop(self, stop_ev: threading.Event, local: int) -> None:
        url = f"http://127.0.0.1:{int(local)}/attach/mic.pcm"
        resp = None
        pending = b""
        try:
            resp = requests.get(
                url, stream=True, timeout=(3, 10), proxies=_LOOPBACK_PROXIES
            )
            if stop_ev.is_set():
                return
            with self._lock:
                if self._conn_stop is stop_ev:
                    self._reader_resp = resp
            if resp.status_code != 200:
                err = ""
                try:
                    data = resp.json()
                    if isinstance(data, dict):
                        err = str(data.get("error") or "")
                except Exception:
                    pass
                raise RuntimeError(
                    err or f"手机麦克风流不可用（HTTP {resp.status_code}）"
                )
            for chunk in resp.iter_content(chunk_size=4096):
                if stop_ev.is_set():
                    break
                if not chunk:
                    continue
                pending += bytes(chunk)
                n = len(pending) & ~1
                if n <= 0:
                    continue
                self._write_mic(stop_ev, pending[:n])
                pending = pending[n:]
            if not stop_ev.is_set():
                raise RuntimeError("手机麦克风数据流已结束")
        except Exception as e:
            if not stop_ev.is_set():
                msg = str(e) or type(e).__name__
                self._handle_link_lost(stop_ev, f"手机麦克风流中断：{msg}")
        finally:
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass
            with self._lock:
                if self._reader_resp is resp:
                    self._reader_resp = None

    def _write_mic(self, stop_ev: threading.Event, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._conn_stop is not stop_ev:
                return
            ring = self._mic_ring
            capacity = len(ring)
            if len(data) > capacity:
                data = data[-capacity:]
            n = len(data)
            start = self._mic_total % capacity
            first = min(n, capacity - start)
            ring[start:start + first] = data[:first]
            if first < n:
                ring[0:n - first] = data[first:]
            self._mic_total += n
            self._mic_last_at = time.time()

    def create_mic_cursor(self) -> Optional[MicCursor]:
        """新连接从当前写位置开始（不吐积压旧声音）。未接入返回 None。"""
        with self._lock:
            if not self._connected or self._conn_stop is None:
                return None
            if self._conn_stop.is_set():
                return None
            cid = self._next_cursor_id
            self._next_cursor_id += 1
            cur = MicCursor(cid, self._mic_total, self._conn_stop)
            self._mic_cursors[cid] = cur
            return cur

    def close_mic_cursor(self, cur: Optional[MicCursor]) -> None:
        if cur is None:
            return
        with self._lock:
            self._mic_cursors.pop(cur.cid, None)

    def iter_mic(self, cur: MicCursor):
        """同步生成器：从环形缓冲按游标取 PCM 块（16k mono s16le）。"""
        try:
            while not cur.stop_event.is_set():
                with self._lock:
                    if not self._connected or self._conn_stop is not cur.stop_event:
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

    # ------------------------------------------------------------------
    # 掉线看门狗
    # ------------------------------------------------------------------
    def _start_watchdog(self, stop_ev: threading.Event, serial: str) -> None:
        t = threading.Thread(
            target=self._watchdog_loop,
            args=(stop_ev, serial),
            daemon=True,
            name="AttachWatchdog",
        )
        with self._lock:
            self._watchdog_thread = t
        t.start()

    def _watchdog_loop(self, stop_ev: threading.Event, serial: str) -> None:
        while not stop_ev.wait(WATCHDOG_INTERVAL_SEC):
            try:
                adb = find_adb()
                r = _run_cmd([adb, "devices", "-l"], timeout=5)
                if r.returncode != 0:
                    continue
                state = None
                for raw in (r.stdout or "").splitlines():
                    parts = raw.split()
                    if len(parts) >= 2 and parts[0] == serial:
                        state = parts[1]
                        break
                if state != "device":
                    reason = ("手机已断开（USB）" if state is None
                              else f"手机状态异常（{state}）")
                    self._handle_link_lost(stop_ev, reason)
                    return
            except Exception:
                continue

    # ------------------------------------------------------------------
    # 状态 / 摄像头
    # ------------------------------------------------------------------
    def status(self) -> dict:
        now = time.time()
        with self._lock:
            if not self._connected:
                return {"ok": True, "connected": False}
            hello = self._hello if isinstance(self._hello, dict) else {}
            last = float(self._mic_last_at or 0.0)
            alive = bool(last > 0 and (now - last) < ALIVE_WINDOW_SEC)
            return {
                "ok": True,
                "connected": True,
                "serial": self._serial,
                "model": self._model,
                "hello": hello,
                "mic": {
                    "bytes": int(self._mic_total),
                    "lastAt": last,
                    "alive": alive,
                },
                "camera": {
                    "lastOkAt": float(self._camera_last_ok or 0.0),
                },
            }

    def connected_summary(self) -> Optional[dict]:
        st = self.status()
        if not st.get("connected"):
            return None
        st = dict(st)
        st.pop("ok", None)
        return st

    def _current_hello(self) -> dict:
        with self._lock:
            return dict(self._hello) if isinstance(self._hello, dict) else {}

    def refresh_hello(self, min_interval: float = 0.0) -> dict:
        """重读手机 /attach/hello（换镜头后同步更新 label/cameraId/分辨率）。

        min_interval>0 时限流，避免每次轮询都打手机；失败保留上次 hello。
        """
        now = time.time()
        with self._lock:
            if not self._connected or not self._local_port:
                return {}
            if min_interval > 0 and (now - self._hello_probe_ts) < min_interval:
                return self._current_hello()
            port = int(self._local_port)
            stop_ev = self._conn_stop
            self._hello_probe_ts = now
        try:
            r = requests.get(
                f"http://127.0.0.1:{port}/attach/hello",
                timeout=(0.5, 1.0),
                proxies=_LOOPBACK_PROXIES,
            )
            if r.status_code != 200:
                return self._current_hello()
            data = r.json()
            if not isinstance(data, dict) or data.get("ok") is not True:
                return self._current_hello()
            with self._lock:
                if self._conn_stop is stop_ev and self._connected:
                    self._hello = data
                    self._model = self._pick_model(
                        data, self._device_model, self._serial
                    )
                    return dict(data)
        except Exception:
            pass
        return self._current_hello()

    def fetch_camera_jpeg(self):
        """取手机当前帧，返回 (bytes|None, 中文错误)。"""
        with self._lock:
            if not self._connected or not self._local_port:
                return None, "手机未接入（USB）"
            port = int(self._local_port)
        url = f"http://127.0.0.1:{port}/attach/camera.jpg"
        # 手机久置后首次取帧可能超时/连接失败，只对这两类自动重试一次；
        # 业务错（HTTP 非 200）和其它 RequestException（如 InvalidURL）不重试。
        r = None
        try:
            for attempt in range(2):
                try:
                    r = requests.get(url, timeout=3, proxies=_LOOPBACK_PROXIES)
                    break
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                    if attempt == 0:
                        time.sleep(0.2)
                        continue
                    raise
        except Exception as e:
            return None, f"取手机画面失败：{type(e).__name__}"
        if r.status_code == 200 and r.content:
            with self._lock:
                self._camera_last_ok = time.time()
            # 换镜头后 hello 里的 cameraId/label/宽高会变：顺手限流刷新一次
            self.refresh_hello(min_interval=1.0)
            return r.content, ""
        self.refresh_hello(min_interval=1.0)
        err = ""
        try:
            data = r.json()
            if isinstance(data, dict):
                err = str(data.get("error") or "")
        except Exception:
            err = ""
        if not err:
            err = f"手机画面不可用（HTTP {r.status_code}）"
        return None, err

    # ------------------------------------------------------------------
    # 推流测试探测通道（adb reverse tcp:9100 → 本机 WebUI 端口）
    # ------------------------------------------------------------------
    def set_probe_port(self, port: int) -> None:
        """记住 WebUI 端口，并启动 10 秒一次的探测通道维护线程（只启动一次）。"""
        try:
            p = int(port or 0)
        except Exception:
            p = 0
        self._probe_port = p
        if p <= 0:
            return
        with self._probe_start_lock:
            if self._probe_watcher_started:
                return
            self._probe_watcher_started = True

        def _watch() -> None:
            while True:
                time.sleep(10)
                try:
                    self.ensure_reverse_probe()
                except Exception:
                    pass

        t = threading.Thread(target=_watch, daemon=True,
                             name="AttachReverseProbe")
        t.start()

    def ensure_reverse_probe(self, serial: str | None = None) -> None:
        """确保每台在线设备都有 `tcp:9100` 反向隧道指向本机 WebUI 端口。

        - 已一致：记入 `_reverse_serials` 并跳过；
        - 有 `tcp:9100` 但 host 端口不对：先 `reverse --remove tcp:9100` 再重建；
        - 只对 `state == "device"` 的设备执行（显式传 serial 时直接用该 serial）；
        - 失败只 print，不抛异常（探测通道坏了不影响 USB 接入本身）。
        """
        port = int(self._probe_port or 0)
        if port <= 0:
            return
        with self._reverse_lock:
            if serial:
                serials = [str(serial).strip()]
            else:
                try:
                    devices = self.list_devices()
                except Exception as e:
                    print(f"{_ts()} [Attach] 列出设备失败，跳过探测通道维护（忽略）: {e}")
                    return
                serials = [
                    str(d.get("serial") or "").strip()
                    for d in devices
                    if d.get("state") == "device" and d.get("serial")
                ]
            if not serials:
                return
            try:
                adb = self._adb()
            except Exception as e:
                print(f"{_ts()} [Attach] 找不到 adb，跳过探测通道维护（忽略）: {e}")
                return
            target = f"tcp:{port}"
            for s in serials:
                try:
                    r = _run_cmd([adb, "-s", s, "reverse", "--list"], timeout=5)
                    if r.returncode != 0:
                        out = ((r.stdout or "") + (r.stderr or "")).strip()
                        print(f"{_ts()} [Attach] {s} reverse --list 失败（忽略）: "
                              f"{out[:120] or 'adb 返回错误'}")
                        continue
                    has_9100 = False
                    host_targets: list[str] = []
                    for raw in (r.stdout or "").splitlines():
                        tokens = raw.split()
                        for idx, tok in enumerate(tokens):
                            if tok != "tcp:9100":
                                continue
                            has_9100 = True
                            for nxt in tokens[idx + 1:]:
                                if nxt.startswith("tcp:"):
                                    host_targets.append(nxt)
                                    break
                    if target in host_targets:
                        self._reverse_serials.add(s)
                        continue
                    if has_9100:
                        rm = _run_cmd(
                            [adb, "-s", s, "reverse", "--remove", "tcp:9100"],
                            timeout=5,
                        )
                        if rm.returncode != 0:
                            out = ((rm.stdout or "") + (rm.stderr or "")).strip()
                            print(f"{_ts()} [Attach] {s} 移除旧探测通道失败（忽略）: "
                                  f"{out[:120] or 'adb 返回错误'}")
                    add = _run_cmd(
                        [adb, "-s", s, "reverse", "tcp:9100", target],
                        timeout=5,
                    )
                    add_out = ((add.stdout or "") + (add.stderr or "")).strip()
                    if add.returncode != 0 or "error" in add_out.lower():
                        print(f"{_ts()} [Attach] {s} 建立探测通道失败（忽略）: "
                              f"{add_out[:120] or 'adb 返回错误'}")
                        continue
                    self._reverse_serials.add(s)
                except Exception as e:
                    print(f"{_ts()} [Attach] 维护 {s} 探测通道失败（忽略）: {e}")

    # ------------------------------------------------------------------
    # 旧 forward 清理 / 进程退出清理
    # ------------------------------------------------------------------
    def _cleanup_stale_forwards(self) -> None:
        try:
            adb = find_adb()
            r = _run_cmd([adb, "forward", "--list"], timeout=5)
        except Exception:
            return
        if r.returncode != 0:
            return
        for raw in (r.stdout or "").splitlines():
            parts = raw.split()
            if (len(parts) >= 3 and parts[1].startswith("tcp:")
                    and parts[2] == f"tcp:{ATTACH_PHONE_PORT}"):
                try:
                    _run_cmd([adb, "forward", "--remove", parts[1]], timeout=5)
                    print(f"{_ts()} [Attach] 已清理旧 USB 转发：{parts[1]} → {parts[2]}")
                except Exception:
                    pass

    def _atexit_cleanup(self) -> None:
        self._probe_port = 0  # 先停掉定时维护，避免退出时又建回来
        with self._lock:
            local = self._local_port
            stop_ev = self._conn_stop
        if stop_ev is not None:
            stop_ev.set()
        if local:
            try:
                adb = find_adb()
                _run_cmd([adb, "forward", "--remove", f"tcp:{int(local)}"], timeout=5)
            except Exception:
                pass
        with self._reverse_lock:
            serials = list(self._reverse_serials)
            self._reverse_serials.clear()
        for s in serials:
            try:
                adb = find_adb()
                _run_cmd([adb, "-s", s, "reverse", "--remove", "tcp:9100"],
                         timeout=5)
            except Exception:
                pass


def _cleanup_stale_forwards_once(manager: AttachManager) -> None:
    global _STALE_CLEAN_DONE
    with _STALE_CLEAN_LOCK:
        if _STALE_CLEAN_DONE:
            return
        _STALE_CLEAN_DONE = True
    manager._cleanup_stale_forwards()