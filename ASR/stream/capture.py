"""音频采集：麦克风 / 系统内录（含自动重连）"""
from __future__ import annotations

import queue
import threading
import time
from typing import Callable, Optional

import numpy as np


# ============================================================
# 麦克风采集（sounddevice InputStream 回调式 + 自动重连）
# ============================================================

def _resample_linear(pcm, src_sr: int, dst_sr: int):
    """线性插值重采样（int16 → int16）。短块、CPU 开销极低。"""
    import numpy as np

    if src_sr == dst_sr or pcm.size == 0:
        return pcm
    n_out = int(round(pcm.size * dst_sr / src_sr))
    if n_out <= 0:
        return pcm
    x_old = np.arange(pcm.size, dtype=np.float32)
    x_new = np.linspace(0, pcm.size - 1, n_out, dtype=np.float32)
    out = np.interp(x_new, x_old, pcm.astype(np.float32))
    return np.clip(out, -32768, 32767).astype(np.int16)


class MicCapture:
    """麦克风采集。

    设计：
      - 用 sd.InputStream 的回调式 API（回调在音频线程）
      - 回调里只做 put_nowait（微秒级），避免阻塞音频线程
      - 独立消费线程负责调用用户 callback（可以做重活）
      - 监控线程负责打开/重连设备（指数退避，最多 10 次）

    线程模型：
        [sounddevice 音频线程] → _audio_queue → [消费线程] → callback
                                                    ↑
                                            [监控线程] 负责开/关设备
    """

    MAX_REOPEN_ATTEMPTS = 10
    QUEUE_SIZE = 100              # 最多缓存 100 块（约 10s @100ms）
    MONITOR_POLL_SEC = 0.5

    def __init__(self, sample_rate: int = 16000, chunk_ms: int = 100,
                 device: Optional[int] = None):
        self.sr = sample_rate
        self.chunk_samples = int(sample_rate * chunk_ms / 1000)
        self.device = device

        self._stop = threading.Event()
        self._callback: Optional[Callable] = None
        self._stream = None

        self._audio_queue: queue.Queue = queue.Queue(maxsize=self.QUEUE_SIZE)
        self._consumer_thread: Optional[threading.Thread] = None
        self._monitor_thread: Optional[threading.Thread] = None

        self._running = False
        self._reopen_count = 0
        self._last_error = ""
        self._dropped_chunks = 0

    # ----------------------------------------------------------
    # 生命周期
    # ----------------------------------------------------------

    def start(self, callback: Callable[[np.ndarray], None]) -> bool:
        try:
            import sounddevice  # noqa: F401
        except ImportError:
            print("[MicCapture] 缺少 sounddevice: pip install sounddevice")
            return False

        self._callback = callback
        self._stop.clear()

        # 消费线程
        self._consumer_thread = threading.Thread(
            target=self._consume_loop, daemon=True,
            name="MicCapture-Consumer",
        )
        self._consumer_thread.start()

        # 监控线程（负责打开/重连）
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, daemon=True,
            name="MicCapture-Monitor",
        )
        self._monitor_thread.start()

        # 等就绪：设备刚被别的程序释放时，打开要 1–2 秒；
        # 原来只等 0.3 秒就报"失败"，上层会重建采集器 → 双路喂音频 → 叠字
        deadline = time.time() + 2.0
        while time.time() < deadline:
            if self._running:
                break
            time.sleep(0.1)
        return self._running

    def stop(self):
        self._stop.set()
        if self._consumer_thread:
            self._consumer_thread.join(timeout=2)
        if self._monitor_thread:
            self._monitor_thread.join(timeout=3)
        self._close_stream()

    # ----------------------------------------------------------
    # 监控线程：打开 / 重连设备
    # ----------------------------------------------------------

    def _monitor_loop(self):
        import sounddevice as sd

        reopen_attempts = 0

        while not self._stop.is_set():
            # ---- 打开设备 ----
            if self._stream is None:
                try:
                    self._stream, self._capture_sr = self._open_stream(sd)
                    self._stream.start()
                    self._running = True
                    if reopen_attempts > 0:
                        self._reopen_count += 1
                        print(f"[MicCapture] 重连成功（累计 "
                              f"{self._reopen_count} 次）")
                    else:
                        extra = ("" if self._capture_sr == self.sr
                                 else f"（原生 {self._capture_sr}Hz，软件重采样 → {self.sr}Hz）")
                        print(f"[MicCapture] 已打开 device={self.device}{extra}")
                    reopen_attempts = 0
                except Exception as e:
                    self._last_error = str(e)
                    self._running = False
                    reopen_attempts += 1
                    if reopen_attempts >= self.MAX_REOPEN_ATTEMPTS:
                        print(f"[MicCapture] 重连 {reopen_attempts} 次失败，"
                              f"退出: {e}")
                        return
                    wait = min(2 ** reopen_attempts, 30)
                    print(f"[MicCapture] 打开失败，{wait}s 后重试 "
                          f"({reopen_attempts}/{self.MAX_REOPEN_ATTEMPTS}): {e}")
                    if self._interruptible_sleep(wait):
                        return
                    continue

            # ---- 健康检查 ----
            time.sleep(self.MONITOR_POLL_SEC)
            if self._stream is not None and not self._stream.active:
                print("[MicCapture] 设备失活，准备重开")
                self._close_stream()
                self._running = False

        self._close_stream()
        self._running = False

    def _open_stream(self, sd):
        """按 16k 打开；打不开就退回设备原生采样率（蓝牙/USB 麦常见）。

        返回 (stream, 实际采集采样率)。
        """
        try:
            st = sd.InputStream(
                samplerate=self.sr, channels=1, dtype="int16",
                blocksize=self.chunk_samples, device=self.device,
                callback=self._sd_callback,
            )
            self._capture_sr = self.sr
            return st, self.sr
        except Exception as e:
            native = None
            try:
                native = int(sd.query_devices(self.device).get("default_samplerate") or 0)
            except Exception:
                native = None
            if not native or native == self.sr:
                raise
            print(f"[MicCapture] {self.sr}Hz 打不开（{type(e).__name__}），"
                  f"改用设备原生 {native}Hz + 软件重采样")
            blk = max(1, int(native * self.chunk_samples / self.sr))
            st = sd.InputStream(
                samplerate=native, channels=1, dtype="int16",
                blocksize=blk, device=self.device,
                callback=self._sd_callback,
            )
            self._capture_sr = native
            return st, native

    # ----------------------------------------------------------
    # sounddevice 音频线程回调
    # ----------------------------------------------------------

    def _sd_callback(self, indata, frames, time_info, status):
        """sounddevice 音频线程回调，只做 put_nowait。

        注意：
            - indata 会被 sounddevice 复用，必须 copy
            - 队列满时丢最老的块（保最新，避免延时累积）
        """
        if self._stop.is_set():
            return
        # indata 是 (frames, 1) 的 int16 buffer，必须 copy
        audio = indata[:, 0].copy()
        # 设备原生采样率 != 16k 时，这里线性重采样（引擎只认 16k）
        cap_sr = getattr(self, "_capture_sr", self.sr)
        if cap_sr and cap_sr != self.sr:
            try:
                audio = _resample_linear(audio, cap_sr, self.sr)
            except Exception:
                pass
        try:
            self._audio_queue.put_nowait(audio)
        except queue.Full:
            # 队列满：丢一块最老的，再塞新的（保实时性）
            self._dropped_chunks += 1
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(audio)
            except queue.Full:
                pass

    # ----------------------------------------------------------
    # 消费线程
    # ----------------------------------------------------------

    def _consume_loop(self):
        """消费线程：从队列取音频，调用用户 callback"""
        while not self._stop.is_set():
            try:
                audio = self._audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if self._callback:
                try:
                    self._callback(audio)
                except Exception as e:
                    print(f"[MicCapture] callback 异常: {e}")

    # ----------------------------------------------------------
    # 工具
    # ----------------------------------------------------------

    def _close_stream(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _interruptible_sleep(self, seconds: float) -> bool:
        """可被打断的 sleep，返回 True 表示被 stop"""
        end = time.time() + seconds
        while time.time() < end:
            if self._stop.is_set():
                return True
            time.sleep(min(0.5, max(0.0, end - time.time())))
        return False

    # ----------------------------------------------------------
    # 状态
    # ----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    @property
    def reopen_count(self) -> int:
        return self._reopen_count

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def dropped_chunks(self) -> int:
        return self._dropped_chunks


# ============================================================
# 手机麦克风（USB 接入）：从助手的 HTTP PCM 流读 16k/mono/s16le
# ============================================================

class PhoneCapture:
    """手机麦克风采集（source="phone"）。

    从助手的 /api/attach/mic.pcm（16 kHz 单声道 int16 LE）读流，
    按 chunk_samples 切块回调 callback(np.int16 ndarray)。
    - 首块超时 1.5 秒判失败（start 返回 False，立即回收线程）
    - 运行中断线：1–2 秒重连，保持 running=True（不回退电脑麦克风）
    """

    CONNECT_TIMEOUT_SEC = 3.0
    READ_TIMEOUT_SEC = 10.0
    FIRST_CHUNK_TIMEOUT_SEC = 1.5
    RETRY_SEC = 1.5

    def __init__(self, sample_rate: int = 16000, chunk_ms: int = 100,
                 url: Optional[str] = None):
        self.sr = sample_rate
        self.chunk_ms = chunk_ms
        self.chunk_samples = int(sample_rate * chunk_ms / 1000)
        self.url = url

        self._stop = threading.Event()
        self._callback: Optional[Callable] = None
        self._thread: Optional[threading.Thread] = None
        self._first_chunk = threading.Event()

        self._running = False
        self._reopen_count = 0
        self._last_error = ""
        self._dropped_chunks = 0
        self._bytes_total = 0

    def start(self, callback: Callable[[np.ndarray], None]) -> bool:
        self._callback = callback
        self._stop.clear()
        self._first_chunk.clear()
        self._running = False
        self._last_error = ""
        if not self.url:
            self._last_error = "未配置手机麦克风地址（phone_url）"
            print("[PhoneCapture] 未配置 phone_url")
            return False
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="PhoneCapture")
        self._thread.start()
        if not self._first_chunk.wait(timeout=self.FIRST_CHUNK_TIMEOUT_SEC):
            self._last_error = (self._last_error
                                or "手机麦克风没有数据（手机未接入或未开 USB 外接）")
            print(f"[PhoneCapture] {self._last_error}")
            self.stop()
            return False
        return True

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._running = False

    def _loop(self):
        try:
            import requests
        except ImportError:
            self._last_error = "缺少 requests（无法读取手机麦克风流）"
            print("[PhoneCapture] 缺少 requests")
            return
        remain = b""
        need = self.chunk_samples * 2
        while not self._stop.is_set():
            resp = None
            try:
                resp = requests.get(self.url, stream=True,
                                    timeout=(self.CONNECT_TIMEOUT_SEC,
                                             self.READ_TIMEOUT_SEC))
                if resp.status_code != 200:
                    self._last_error = (
                        f"手机麦克风未接入或不可用（HTTP {resp.status_code}）")
                    print(f"[PhoneCapture] {self._last_error}")
                else:
                    self._last_error = ""
                    remain = b""
                    for chunk in resp.iter_content(chunk_size=4096):
                        if self._stop.is_set():
                            break
                        if not chunk:
                            continue
                        self._bytes_total += len(chunk)
                        remain += chunk
                        while len(remain) >= need:
                            block = remain[:need]
                            remain = remain[need:]
                            pcm = np.frombuffer(block, dtype="<i2").copy()
                            self._running = True
                            self._first_chunk.set()
                            try:
                                self._callback(pcm)
                            except Exception as e:
                                print(f"[PhoneCapture] callback 异常: {e}")
            except Exception as e:
                if not self._stop.is_set():
                    self._reopen_count += 1
                    self._last_error = (
                        f"手机麦克风断线，正在重连（{type(e).__name__}）")
                    print(f"[PhoneCapture] {self._last_error}")
            finally:
                try:
                    if resp is not None:
                        resp.close()
                except Exception:
                    pass
            if not self._stop.is_set():
                self._sleep_retry()
        self._running = False

    def _sleep_retry(self):
        end = time.time() + self.RETRY_SEC
        while time.time() < end:
            if self._stop.is_set():
                return
            time.sleep(0.1)

    @property
    def running(self) -> bool:
        return self._running

    @property
    def reopen_count(self) -> int:
        return self._reopen_count

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def dropped_chunks(self) -> int:
        return self._dropped_chunks


# ============================================================
# 系统内录（soundcard WASAPI loopback + 自动重连）
# ============================================================

class LoopbackCapture:
    """系统内录（soundcard WASAPI loopback）。

    soundcard 没有回调式 API，只能阻塞式 record(numframes=N)。
    这里通过：
      - 短 chunk（100ms）→ stop 响应延迟 ≤ 100ms
      - 连续失败 5 次触发重开
      - 外层指数退避重连
    """

    MAX_REOPEN_ATTEMPTS = 10
    CONSECUTIVE_FAIL_THRESHOLD = 5

    def __init__(self, sample_rate: int = 16000, chunk_ms: int = 100,
                 device_index: Optional[int] = None):
        self.sr = sample_rate
        self.chunk_samples = int(sample_rate * chunk_ms / 1000)
        self.device_index = device_index

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._callback: Optional[Callable] = None

        self._running = False
        self._reopen_count = 0
        self._last_error = ""

    # ----------------------------------------------------------
    # 生命周期
    # ----------------------------------------------------------

    def start(self, callback: Callable[[np.ndarray], None]) -> bool:
        try:
            import soundcard  # noqa: F401
        except ImportError:
            print("[LoopbackCapture] 缺少 soundcard: pip install soundcard")
            return False

        self._callback = callback
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="LoopbackCapture",
        )
        self._thread.start()

        time.sleep(0.3)
        return self._running

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    # ----------------------------------------------------------
    # 主循环（含重连）
    # ----------------------------------------------------------

    def _loop(self):
        import soundcard as sc
        import warnings
        warnings.filterwarnings("ignore", message=".*data discontinuity.*")

        reopen_attempts = 0

        while not self._stop.is_set():
            try:
                # ---- 打开设备 ----
                speakers = sc.all_speakers()
                if (self.device_index is None
                        or self.device_index >= len(speakers)):
                    speaker = sc.default_speaker()
                else:
                    speaker = speakers[self.device_index]

                mic = sc.get_microphone(
                    id=str(speaker.name), include_loopback=True,
                )

                with mic.recorder(samplerate=self.sr, channels=1) as rec:
                    self._running = True
                    if reopen_attempts > 0:
                        self._reopen_count += 1
                        print(f"[LoopbackCapture] 重连成功（累计 "
                              f"{self._reopen_count} 次）")
                    else:
                        print(f"[LoopbackCapture] 采集: {speaker.name}")
                    reopen_attempts = 0

                    # ---- 读取循环 ----
                    consecutive_fail = 0
                    while not self._stop.is_set():
                        try:
                            data = rec.record(numframes=self.chunk_samples)
                        except Exception as e:
                            self._last_error = str(e)
                            consecutive_fail += 1
                            if consecutive_fail >= self.CONSECUTIVE_FAIL_THRESHOLD:
                                raise RuntimeError(
                                    f"连续 {consecutive_fail} 次读取失败: {e}"
                                )
                            time.sleep(0.05)
                            continue

                        if data is None or len(data) == 0:
                            continue

                        consecutive_fail = 0
                        if data.ndim > 1:
                            data = data.mean(axis=1)
                        audio_16 = np.clip(
                            data * 32767, -32768, 32767
                        ).astype(np.int16)

                        if self._callback:
                            try:
                                self._callback(audio_16)
                            except Exception as e:
                                print(f"[LoopbackCapture] callback 异常: {e}")

            except Exception as e:
                self._last_error = str(e)
                self._running = False
                reopen_attempts += 1
                if reopen_attempts >= self.MAX_REOPEN_ATTEMPTS:
                    print(f"[LoopbackCapture] 重连 {reopen_attempts} 次失败，"
                          f"退出: {e}")
                    break
                wait = min(2 ** reopen_attempts, 30)
                print(f"[LoopbackCapture] 采集异常，{wait}s 后重试 "
                      f"({reopen_attempts}/{self.MAX_REOPEN_ATTEMPTS}): {e}")
                if self._interruptible_sleep(wait):
                    break
                continue

            # 正常退出 with 块（stop 触发）
            self._running = False

        self._running = False

    # ----------------------------------------------------------
    # 工具
    # ----------------------------------------------------------

    def _interruptible_sleep(self, seconds: float) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if self._stop.is_set():
                return True
            time.sleep(min(0.5, max(0.0, end - time.time())))
        return False

    # ----------------------------------------------------------
    # 状态
    # ----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    @property
    def reopen_count(self) -> int:
        return self._reopen_count

    @property
    def last_error(self) -> str:
        return self._last_error