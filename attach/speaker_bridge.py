#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""手机扬声器桥：抓电脑默认播放设备的声音（WASAPI 回环）→ 手机外放。

链路：soundcard 0.4.6 回环录音（48 kHz / 2ch float32）
      → 平均成单声道 → s16le
      → 裸 socket POST /attach/speaker（adb forward 本地端口）
      → 手机 MU 2.12 AudioTrack（手机媒体音量）。

设计约束（plan-20261220-speaker.md v2）：
- 不用 requests 生成器（会发 chunked 且拿不到早响应）；
- 先读响应头（200/409/400…）再推 PCM；停止只 shutdown(SHUT_WR)，绝不发 0\r\n\r\n；
- 每轮重取 attach_mgr.local_port()，断线/409 都退避重试，线程不退出；
- start() 只检查接入并起线程，不阻塞；status() 只读快照、不做阻塞 IO。
"""
from __future__ import annotations

import atexit
import os
import socket
import threading
import time
from collections import deque
from typing import Optional

SAMPLE_RATE = 48000
CHANNELS = 2
CHUNK_FRAMES = 4800            # 100 ms @ 48 kHz
PEAK_WINDOW_SEC = 3.0
IDLE_RETRY_SEC = 0.5
RETRY_SEC = 2.0
HEADER_MAX_BYTES = 4096
LOG_THROTTLE_SEC = 10.0

_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = 0x80010106

ERR_NEED_ATTACH = "先在上面接入手机"
ERR_LINK_LOST = "手机断开了，等它回来"
ERR_BUSY = "手机正在放另一路声音"
ERR_NO_SOUNDCARD = "缺少声音采集组件（soundcard）"
ERR_NO_SPEAKER = "没找到播放设备（扬声器）"
ERR_CAPTURE = "抓不到电脑正在放的声音"

REQUEST_BYTES = (
    b"POST /attach/speaker HTTP/1.1\r\n"
    b"Host: 127.0.0.1\r\n"
    b"Connection: close\r\n"
    b"X-Audio-Format: pcm-s16le-48000-mono\r\n"
    b"\r\n"
)


class _CaptureError(RuntimeError):
    """抓声失败（str(e) 就是中文提示）。"""


class _AbortAttempt(Exception):
    """本次尝试不推流，按 wait_sec 退避后重来（用于 409/非 200/端口变化）。"""

    def __init__(self, wait_sec: float):
        super().__init__(wait_sec)
        self.wait_sec = float(wait_sec)


def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _com_init():
    """在当前线程显式初始化 COM；返回 (是否由本函数持有, hr)。

    soundcard 的模块级 _COMLibrary() 只在 import 那一线程初始化 COM。
    SpeakerBridge 每次 start() 都新起推流线程，所以每条推流线程都必须
    自己 CoInitializeEx，否则第二次 start 的 CoCreateInstance 会返回
    0x800401f0（CO_E_NOTINITIALIZED），表现成「没找到播放设备」。
    """
    if os.name != "nt":
        return False, 0
    try:
        import ctypes
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        ole32.CoInitializeEx.restype = ctypes.c_long
        hr = int(ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED))
    except Exception:
        return False, -1
    hr_u = hr & 0xFFFFFFFF
    if hr_u in (0, 1):
        # S_OK / S_FALSE：本线程拿到一次 COM 初始化引用
        return True, hr_u
    if hr_u == _RPC_E_CHANGED_MODE:
        # 本线程已用别的 apartment 模式初始化过 COM：可继续用，但不能由我们反初始化
        return False, hr_u
    return False, hr_u


def _com_uninit() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        ole32 = ctypes.windll.ole32
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoUninitialize()
    except Exception:
        pass


class SpeakerBridge:
    """抓电脑默认播放设备的回环声音，通过 attach 通道推到手机外放。"""

    def __init__(self, attach_mgr):
        self.attach_mgr = attach_mgr
        self._op_lock = threading.RLock()
        self._lock = threading.Lock()

        self._running = False
        self._ever_streamed = False
        self._error = ""
        self._sent_bytes = 0
        self._last_sent_at = 0.0
        self._peaks: deque = deque()
        self._log_ts: dict = {}

        self._stop_ev: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None
        self._rec = None

        try:
            atexit.register(self._atexit_cleanup)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 生命周期 / 状态
    # ------------------------------------------------------------------
    def start(self) -> dict:
        """打开开关：检查接入 → 起推流线程，立即返回（不阻塞）。"""
        with self._op_lock:
            with self._lock:
                t = self._thread
                running_now = bool(
                    self._running and t is not None and t.is_alive()
                )
                if not running_now:
                    # 新一次 start 不带上一次的旧错
                    self._error = ""
            if running_now:
                return self._snapshot(ok=True)
            if not self._attach_connected():
                with self._lock:
                    self._error = ERR_NEED_ATTACH
                self._log_throttled(
                    "need_attach",
                    f"{_ts()} [Speaker] {ERR_NEED_ATTACH}，不启动推流",
                )
                return self._snapshot(ok=False)
            stop_ev = threading.Event()
            with self._lock:
                self._stop_ev = stop_ev
                self._ever_streamed = False
                self._error = ""
                self._sent_bytes = 0
                self._last_sent_at = 0.0
                self._peaks.clear()
                self._running = True
                t = threading.Thread(
                    target=self._run, args=(stop_ev,),
                    daemon=True, name="SpeakerBridge",
                )
                self._thread = t
                t.start()
            return self._snapshot(ok=True)

    def stop(self) -> dict:
        """关闭开关：置停止事件 → SHUT_WR + close → 等线程退出 → 清字段。"""
        with self._op_lock:
            with self._lock:
                stop_ev = self._stop_ev
                sock = self._sock
                t = self._thread
            if stop_ev is not None:
                stop_ev.set()
            if sock is not None:
                self._shutdown_and_close(sock)
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)
            with self._lock:
                self._running = False
                self._ever_streamed = False
                self._error = ""
                self._sent_bytes = 0
                self._last_sent_at = 0.0
                self._peaks.clear()
                self._sock = None
                self._rec = None
                self._thread = None
                self._stop_ev = None
            return self._snapshot(ok=True)

    def status(self) -> dict:
        """只读快照；不做阻塞 IO、不抢推流锁。"""
        return self._snapshot(ok=True)

    # ------------------------------------------------------------------
    # 状态辅助
    # ------------------------------------------------------------------
    def _attach_connected(self) -> bool:
        mgr = self.attach_mgr
        if mgr is None:
            return False
        try:
            st = mgr.status()
            if isinstance(st, dict) and "connected" in st:
                return bool(st.get("connected"))
        except Exception:
            pass
        try:
            cs = mgr.connected_summary()
            if isinstance(cs, dict):
                return bool(cs)
        except Exception:
            pass
        try:
            return bool(mgr.is_connected())
        except Exception:
            return False

    def _safe_local_port(self) -> int:
        mgr = self.attach_mgr
        if mgr is None:
            return 0
        try:
            return int(mgr.local_port() or 0)
        except Exception:
            return 0

    def _snapshot(self, ok: bool = True) -> dict:
        connected = self._attach_connected()
        now = time.time()
        with self._lock:
            cutoff = now - PEAK_WINDOW_SEC
            while self._peaks and self._peaks[0][0] < cutoff:
                self._peaks.popleft()
            peak = max((p for _t, p in self._peaks), default=0.0)
            running = bool(self._running)
            err = self._error
            if err == ERR_NEED_ATTACH and connected:
                err = ""
            sent = int(self._sent_bytes)
            last = float(self._last_sent_at)
        return {
            "ok": bool(ok),
            "running": running,
            "error": err,
            "attach_connected": bool(connected),
            "sent_bytes": sent,
            "last_sent_at": last,
            "peak": round(float(peak), 4),
        }

    def _set_error(self, msg: str) -> None:
        with self._lock:
            self._error = str(msg or "")

    def _log_throttled(self, key: str, msg: str,
                       gap: float = LOG_THROTTLE_SEC) -> None:
        now = time.time()
        with self._lock:
            last = float(self._log_ts.get(key, 0.0))
            if now - last < gap:
                return
            self._log_ts[key] = now
        try:
            print(msg)
        except Exception:
            pass

    def _atexit_cleanup(self) -> None:
        try:
            self.stop()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 推流线程
    # ------------------------------------------------------------------
    def _run(self, stop_ev: threading.Event) -> None:
        # B-B1：每条推流线程各自初始化 COM（soundcard 的模块级 _COMLibrary
        # 只在 import 那一线程初始化；第二次 start 是新线程，不初始化会在
        # CoCreateInstance 报 0x800401f0「没找到播放设备」）。
        com_owned, _com_hr = _com_init()
        try:
            try:
                import numpy as np
            except Exception as e:
                self._set_error(ERR_NO_SOUNDCARD)
                self._log_throttled(
                    "numpy", f"{_ts()} [Speaker] {ERR_NO_SOUNDCARD}: {e}"
                )
                return

            while not stop_ev.is_set():
                lp = self._safe_local_port()
                if lp <= 0:
                    err = ERR_LINK_LOST if self._ever_streamed else ERR_NEED_ATTACH
                    self._set_error(err)
                    self._log_throttled(
                        "no_port",
                        f"{_ts()} [Speaker] {err}，等待重试",
                    )
                    if stop_ev.wait(IDLE_RETRY_SEC):
                        break
                    continue

                # B-B2：先打开回环录音并进入 with rec（确认能抓），再连手机。
                # 抓声失败时绝不往手机开 200 空流，避免反复建/删 AudioTrack。
                rec_cm = None
                sock = None
                retry_wait = RETRY_SEC
                try:
                    _name, rec_cm = self._open_recorder()
                    try:
                        rec = rec_cm.__enter__()
                    except Exception as e:
                        raise _CaptureError(ERR_CAPTURE) from e
                    with self._lock:
                        self._rec = rec

                    if stop_ev.is_set():
                        raise _AbortAttempt(0.0)

                    # 开录音期间手机可能刚断开/换端口，连之前再核对一次
                    if self._safe_local_port() != lp:
                        self._set_error(ERR_LINK_LOST)
                        self._log_throttled(
                            "port_before_connect",
                            f"{_ts()} [Speaker] {ERR_LINK_LOST}",
                        )
                        raise _AbortAttempt(IDLE_RETRY_SEC)

                    sock = socket.create_connection(("127.0.0.1", lp), timeout=3.0)
                    with self._lock:
                        self._sock = sock
                    if stop_ev.is_set():
                        raise _AbortAttempt(0.0)

                    sock.settimeout(3.0)
                    sock.sendall(REQUEST_BYTES)
                    code = self._read_http_status(sock)
                    if code != 200:
                        if code == 409:
                            err = ERR_BUSY
                        else:
                            err = f"手机拒绝了扬声器请求（HTTP {code}）"
                        self._set_error(err)
                        self._log_throttled(
                            f"http_{code}", f"{_ts()} [Speaker] {err}"
                        )
                        raise _AbortAttempt(RETRY_SEC)

                    sock.settimeout(None)
                    with self._lock:
                        self._ever_streamed = True
                        self._error = ""

                    self._stream_loop(stop_ev, sock, rec, lp, np)
                except _AbortAttempt as e:
                    retry_wait = e.wait_sec
                except _CaptureError as e:
                    self._set_error(str(e))
                    self._log_throttled(
                        "capture", f"{_ts()} [Speaker] {e}"
                    )
                except OSError as e:
                    if not stop_ev.is_set():
                        self._set_error(ERR_LINK_LOST)
                        self._log_throttled(
                            "link",
                            f"{_ts()} [Speaker] {ERR_LINK_LOST}：{type(e).__name__}: {e}",
                        )
                except Exception as e:
                    self._set_error("手机扬声器推流出错，稍后重试")
                    self._log_throttled(
                        "other",
                        f"{_ts()} [Speaker] 推流出错：{type(e).__name__}: {e}",
                    )
                finally:
                    # 中途 record 抛错 / 409 / 非 200 / 断线 / stop：先 SHUT_WR
                    # 再 close（绝不发 0\r\n\r\n），并清掉当前发送/录音引用，
                    # 下一次循环重新开 recorder 再连手机（不空连）。
                    if sock is not None:
                        self._shutdown_and_close(sock)
                    with self._lock:
                        if self._sock is sock:
                            self._sock = None
                        self._rec = None
                    if rec_cm is not None:
                        try:
                            rec_cm.__exit__(None, None, None)
                        except Exception:
                            pass

                if stop_ev.is_set():
                    break
                if retry_wait > 0 and stop_ev.wait(retry_wait):
                    break
        finally:
            if com_owned:
                _com_uninit()
            with self._lock:
                if self._stop_ev is stop_ev:
                    self._running = False
                    self._sock = None
                    self._rec = None

    def _stream_loop(self, stop_ev: threading.Event, sock: socket.socket,
                     rec, lp: int, np) -> None:
        while not stop_ev.is_set():
            if self._safe_local_port() != lp:
                self._set_error(ERR_LINK_LOST)
                self._log_throttled(
                    "port_changed", f"{_ts()} [Speaker] {ERR_LINK_LOST}"
                )
                return
            try:
                data = rec.record(numframes=CHUNK_FRAMES)
            except Exception as e:
                if stop_ev.is_set():
                    return
                self._set_error(ERR_CAPTURE)
                # 中途抓声失败：这一路已不可用，清掉本次发送统计，回到
                # 「重新开 recorder」的循环（socket 在 _run finally 里 SHUT_WR+close）
                with self._lock:
                    self._sent_bytes = 0
                    self._last_sent_at = 0.0
                    self._peaks.clear()
                self._log_throttled(
                    "record",
                    f"{_ts()} [Speaker] {ERR_CAPTURE}：{type(e).__name__}: {e}",
                )
                return
            if stop_ev.is_set():
                return
            if data is None or len(data) == 0:
                continue

            arr = np.asarray(data, dtype=np.float32)
            if arr.ndim > 1:
                mono = arr.mean(axis=1)
            else:
                mono = arr.reshape(-1)
            if mono.size == 0:
                continue

            block_peak = float(np.max(np.abs(mono)))
            if block_peak > 1.0:
                block_peak = 1.0
            pcm = np.clip(mono * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()
            if not pcm:
                continue

            try:
                sock.sendall(pcm)
            except OSError as e:
                if stop_ev.is_set():
                    return
                self._set_error(ERR_LINK_LOST)
                self._log_throttled(
                    "send",
                    f"{_ts()} [Speaker] {ERR_LINK_LOST}：{type(e).__name__}: {e}",
                )
                return

            now = time.time()
            with self._lock:
                self._sent_bytes += len(pcm)
                self._last_sent_at = now
                self._peaks.append((now, block_peak))
                cutoff = now - PEAK_WINDOW_SEC
                while self._peaks and self._peaks[0][0] < cutoff:
                    self._peaks.popleft()

    # ------------------------------------------------------------------
    # 抓声 / HTTP 工具
    # ------------------------------------------------------------------
    @staticmethod
    def _shutdown_and_close(sock) -> None:
        """停一路推流：先 SHUT_WR 再 close，绝不发 0\r\n\r\n。"""
        try:
            sock.shutdown(socket.SHUT_WR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass

    def _open_recorder(self):
        # 必须在线程内 import：配合 _run 开头的每线程 COM 初始化，
        # 首次 start 的线程完成 import，后续新线程也各自有 COM。
        try:
            import soundcard as sc
        except Exception as e:
            raise _CaptureError(ERR_NO_SOUNDCARD) from e
        try:
            spk = sc.default_speaker()
        except Exception as e:
            raise _CaptureError(ERR_NO_SPEAKER) from e
        if spk is None:
            raise _CaptureError(ERR_NO_SPEAKER)
        try:
            mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
        except Exception as e:
            raise _CaptureError(ERR_NO_SPEAKER) from e
        if mic is None:
            raise _CaptureError(ERR_NO_SPEAKER)
        try:
            rec_cm = mic.recorder(samplerate=SAMPLE_RATE, channels=CHANNELS)
        except Exception as e:
            raise _CaptureError(ERR_CAPTURE) from e
        return str(getattr(spk, "name", "") or ""), rec_cm

    @staticmethod
    def _read_http_status(sock: socket.socket) -> int:
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > HEADER_MAX_BYTES:
                raise OSError("HTTP 响应头过长")
            chunk = sock.recv(1024)
            if not chunk:
                raise OSError("手机在返回响应头前断开了连接")
            buf += chunk
        head = buf.split(b"\r\n\r\n", 1)[0]
        first = head.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
        parts = first.split()
        if len(parts) < 2 or not parts[0].startswith("HTTP/"):
            raise OSError("手机返回了无法识别的 HTTP 响应")
        try:
            return int(parts[1])
        except ValueError as e:
            raise OSError("手机返回了无法识别的 HTTP 状态码") from e

    @staticmethod
    def _close_sock(sock) -> None:
        try:
            sock.close()
        except Exception:
            pass


__all__ = ["SpeakerBridge"]