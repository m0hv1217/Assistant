#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AsyncAudioAffectWorker —— 异步 Audio SER 推理（线程隔离版）

与 CV 的 AsyncAffectWorker 的关键差异：
    1. CV 用"覆盖式 slot"（图像帧可以丢，只关心最新）
       Audio 用"队列"（音频块不能丢，丢了会导致识别错误）
    2. CV 的 extractor 是一次性推理（每帧独立）
       Audio 的 extractor 是累积式（窗口满才推理）
    3. interval 在这里的语义是"事件推送节流"
       —— 推理照常发生，但推送频率不超过 1/interval

线程模型：
    [主线程 / Stream ASR 采集线程]
        │ submit(audio_int16)
        ▼
    [音频队列 (maxsize)]
        │ get()
        ▼
    [工作线程]
        → extractor.feed(audio)
            → 累积到窗口 → 推理 → AudioStateVector
                                    ↓
                              latest_vector
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Callable, Optional

import numpy as np

from .vector import AudioStateVector, empty_vector


class AsyncAudioAffectWorker:
    """异步 Audio SER 推理线程（线程隔离版）

    参数：
        extractor_factory: 无参函数，返回 AudioAffectExtractor 实例。
                           在**工作线程内**调用，保证模型只在该线程创建与使用。
        interval_sec:      两次**事件推送**之间的最小间隔（秒）。
                           推理照常发生，但推送频率被节流。
                           设为 0 可关闭节流（所有推理结果都推送）。
        enabled:           是否启用
        queue_size:        音频队列容量（默认 200 块，约 20s @100ms）
        warmup_seconds:    预热音频时长（秒），默认 2.0。
                           用静音触发模型加载，避免第一段真实音频被浪费。
    """

    def __init__(self,
                 extractor_factory: Callable[[], object],
                 interval_sec: float = 2.0,
                 enabled: bool = True,
                 queue_size: int = 200,
                 warmup_seconds: float = 2.0):
        self._factory = extractor_factory
        self.interval = max(0.0, interval_sec)
        self.enabled = enabled
        self._warmup_seconds = warmup_seconds

        # 工作线程内创建的 extractor（主线程绝不访问）
        self._extractor = None
        self._ready = threading.Event()
        self._init_error: Optional[str] = None

        # 音频队列（不是覆盖式 slot —— 音频块不能丢）
        self._queue_size = queue_size
        self._audio_queue: queue.Queue = queue.Queue(maxsize=queue_size)

        # 最新结果
        self._latest_vector: AudioStateVector = empty_vector()
        self._latest_lock = threading.Lock()

        # 推送节流
        self._last_emit_time: float = 0.0

        # 线程控制
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # 统计
        self.total_infers = 0          # extractor 成功产出向量的次数
        self.total_dropped = 0         # 队列满丢弃的音频块数
        self.total_throttled = 0       # 被节流丢弃的推送次数
        self.total_ms = 0.0

    # ========================================================
    # 生命周期
    # ========================================================

    def start(self):
        """启动工作线程。extractor 会在该线程内创建。"""
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="AsyncAudioAffect",
        )
        self._thread.start()
        print(f"[AsyncAudioAffect] 已启动 "
              f"(interval={self.interval}s, queue={self._queue_size})")

    def wait_ready(self, timeout: float = 60.0) -> bool:
        """
        等待 extractor 在工作线程内加载完成（含预热）。
        返回 True 表示成功，False 表示超时或加载失败。
        """
        ok = self._ready.wait(timeout=timeout)
        if not ok:
            print(f"[AsyncAudioAffect] 等待就绪超时（{timeout}s）")
            return False
        if self._init_error:
            print(f"[AsyncAudioAffect] 加载失败: {self._init_error}")
            return False
        return True

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        print(f"[AsyncAudioAffect] 已停止，"
              f"推理 {self.total_infers} 次，"
              f"丢弃 {self.total_dropped} 块，"
              f"节流 {self.total_throttled} 次")

    # ========================================================
    # 主线程接口
    # ========================================================

    def submit(self, audio_int16: np.ndarray):
        """提交一块音频（非阻塞）。

        队列满时的策略：
            - 丢弃最老的块（保实时性）
            - 再塞入新块
        —— 不能像 CV 那样直接覆盖最新帧，因为音频是连续的，
           丢块会导致后续识别断裂。

        注意：调用方传入的 ndarray 应确保不会被后续修改
        （Stream ASR 的 capture 回调里 `indata[:, 0].copy()` 已保证）。
        """
        if not self.enabled or audio_int16 is None or len(audio_int16) == 0:
            return
        try:
            self._audio_queue.put_nowait(audio_int16)
        except queue.Full:
            # 队列满：丢一块最老的，再塞新的
            self.total_dropped += 1
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(audio_int16)
            except queue.Full:
                pass

    def latest(self) -> AudioStateVector:
        """取最新向量（立即返回）"""
        with self._latest_lock:
            return self._latest_vector

    # ========================================================
    # 工作线程
    # ========================================================

    def _loop(self):
        # ---------- 1. 线程内创建 extractor ----------
        try:
            print("[AsyncAudioAffect] 在工作线程内创建 extractor...")
            t0 = time.time()
            self._extractor = self._factory()
            print(f"[AsyncAudioAffect] extractor 已创建，"
                  f"耗时 {time.time() - t0:.2f}s")
        except Exception as e:
            self._init_error = f"{type(e).__name__}: {e}"
            print(f"[AsyncAudioAffect] 创建失败: {self._init_error}")
            self._ready.set()
            return

        # ---------- 2. 预热（用静音触发模型加载）----------
        if self._warmup_seconds > 0:
            try:
                print(f"[AsyncAudioAffect] 预热中"
                      f"（{self._warmup_seconds}s 静音）...")
                t0 = time.time()
                # 优先从 extractor 读 sr，读不到就用默认 16000
                sample_rate = getattr(self._extractor, "sr", 16000)
                warmup = np.zeros(
                    int(sample_rate * self._warmup_seconds), dtype=np.int16
                )
                self._extractor.feed(warmup)
                print(f"[AsyncAudioAffect] 预热完成，"
                      f"耗时 {time.time() - t0:.1f}s")
            except Exception as e:
                # 预热失败不阻止就绪——真实音频进来时还会再试
                print(f"[AsyncAudioAffect] 预热失败（不影响后续）: "
                      f"{type(e).__name__}: {e}")

        # ---------- 3. 标记就绪 ----------
        self._ready.set()
        print("[AsyncAudioAffect] 就绪")

        # ---------- 4. 处理循环 ----------
        while not self._stop.is_set():
            # 取出音频块（可被打断）
            try:
                audio = self._audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if self._stop.is_set():
                break

            # feed 给 extractor（内部累积，窗口满才推理）
            try:
                t0 = time.time()
                v = self._extractor.feed(audio)
                elapsed_ms = (time.time() - t0) * 1000
                self.total_ms += elapsed_ms
            except Exception as e:
                print(f"[AsyncAudioAffect] feed 异常: "
                      f"{type(e).__name__}: {e}")
                continue

            if v is None:
                # 窗口未满，继续累积
                continue

            # ---- 得到向量，检查推送节流 ----
            self.total_infers += 1
            now = time.time()
            if self.interval > 0 and (now - self._last_emit_time) < self.interval:
                self.total_throttled += 1
                continue
            self._last_emit_time = now

            with self._latest_lock:
                self._latest_vector = v

    # ========================================================
    # 诊断
    # ========================================================

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._extractor is not None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def queue_size(self) -> int:
        """当前队列中积压的音频块数"""
        return self._audio_queue.qsize()

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_infers) if self.total_infers > 0 else 0.0
        return {
            "enabled": self.enabled,
            "interval_sec": self.interval,
            "ready": self.is_ready,
            "running": self.is_running,
            "init_error": self._init_error,
            "queue_size": self.queue_size,
            "total_infers": self.total_infers,
            "total_dropped": self.total_dropped,
            "total_throttled": self.total_throttled,
            "avg_ms": round(avg_ms, 1),
        }

    def reset_stats(self):
        self.total_infers = 0
        self.total_dropped = 0
        self.total_throttled = 0
        self.total_ms = 0.0