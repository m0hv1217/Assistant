#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
AsyncAffectWorker —— 异步 affect 推理（线程隔离版）

关键设计：
    1. py-feat 的 Detector 不是线程安全的
       → extractor 完全在工作线程内创建和使用，主线程绝不碰 py-feat
    2. AffectExtractor 是惰性加载（第一次 extract 时才加载模型）
       → 工作线程加载完后主动用 warmup_frame 跑一次，再标记 ready
    3. 主线程只做 submit（非阻塞覆盖）和 latest（立即返回）
    4. 限速基准是"上次推理结束时间"，而非开始时间

用法：
    worker = AsyncAffectWorker(
        extractor_factory=lambda: AffectExtractor(
            device="cpu", emotion_model="svm",
            use_resize=True, max_side=480,
        ),
        interval_sec=1.5,
        warmup_frame=sample_img,   # 传给工作线程做预热
    )
    worker.start()
    worker.wait_ready(timeout=60)   # 等模型真正加载完

    worker.submit(frame, bbox=..., person_name=..., frame_id=...)
    v = worker.latest()
    ...
    worker.stop()
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from cv.affect.vector import VisualStateVector, empty_vector


# ============================================================
# 最新帧槽
# ============================================================

@dataclass
class _Slot:
    frame: Optional[np.ndarray] = None
    bbox: Optional[tuple] = None
    person_name: Optional[str] = None
    frame_id: int = 0
    submitted_at: float = 0.0


# ============================================================
# AsyncAffectWorker
# ============================================================

class AsyncAffectWorker:
    """异步 affect 推理线程（线程隔离版）

    参数：
        extractor_factory: 无参函数，返回 AffectExtractor 实例。
                           在**工作线程内**调用，保证 py-feat 只在该线程创建与使用。
        interval_sec:      两次推理"结束"之间的最小间隔（秒）
        enabled:           是否启用
        warmup_frame:      可选，预热帧（BGR）。提供后工作线程会在 extractor
                           对象创建后主动用它跑一次推理，触发 py-feat 真正加载，
                           然后才标记 ready。
    """

    def __init__(self, extractor_factory: Callable[[], object],
                 interval_sec: float = 1.5,
                 enabled: bool = True,
                 warmup_frame: Optional[np.ndarray] = None):
        self._factory = extractor_factory
        self.interval = max(0.1, interval_sec)
        self.enabled = enabled
        self._warmup_frame = warmup_frame

        # 工作线程内创建的 extractor（主线程绝不访问）
        self._extractor = None
        self._ready = threading.Event()
        self._init_error: Optional[str] = None

        # 最新帧槽
        self._slot = _Slot()
        self._slot_lock = threading.Lock()

        # 最新结果
        self._latest_vector: VisualStateVector = empty_vector()
        self._latest_lock = threading.Lock()

        # 线程控制
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # 统计
        self.total_infers = 0
        self.total_dropped = 0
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
            target=self._loop, daemon=True, name="AsyncAffectWorker",
        )
        self._thread.start()
        print(f"[AsyncAffect] 已启动 (interval={self.interval}s)")

    def wait_ready(self, timeout: float = 60.0) -> bool:
        """
        等待 extractor 在工作线程内加载完成（含预热）。
        返回 True 表示成功，False 表示超时或加载失败。
        """
        ok = self._ready.wait(timeout=timeout)
        if not ok:
            print(f"[AsyncAffect] 等待就绪超时（{timeout}s）")
            return False
        if self._init_error:
            print(f"[AsyncAffect] 加载失败: {self._init_error}")
            return False
        return True

    def stop(self, timeout: float = 5.0):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        print(f"[AsyncAffect] 已停止，"
              f"推理 {self.total_infers} 次，丢弃 {self.total_dropped} 帧")

    # ========================================================
    # 主线程接口
    # ========================================================

    def submit(self, frame: np.ndarray,
               bbox: Optional[tuple] = None,
               person_name: Optional[str] = None,
               frame_id: int = 0):
        """提交一帧（非阻塞、覆盖式）"""
        if not self.enabled or frame is None or frame.size == 0:
            return
        with self._slot_lock:
            if self._slot.frame is not None:
                self.total_dropped += 1
            self._slot.frame = frame
            self._slot.bbox = bbox
            self._slot.person_name = person_name
            self._slot.frame_id = frame_id
            self._slot.submitted_at = time.time()
        self._wake.set()

    def latest(self) -> VisualStateVector:
        """取最新向量（立即返回）"""
        with self._latest_lock:
            return self._latest_vector

    # ========================================================
    # 工作线程
    # ========================================================

    def _loop(self):
        # ---------- 1. 线程内创建 extractor ----------
        try:
            print("[AsyncAffect] 在工作线程内创建 extractor...")
            t0 = time.time()
            self._extractor = self._factory()
            elapsed = time.time() - t0
            print(f"[AsyncAffect] extractor 对象已创建，耗时 {elapsed:.2f}s")
        except Exception as e:
            self._init_error = f"{type(e).__name__}: {e}"
            print(f"[AsyncAffect] extractor 创建失败: {self._init_error}")
            self._ready.set()
            return

        # ---------- 2. 主动预热（触发 py-feat 惰性加载）----------
        if self._warmup_frame is not None:
            try:
                print("[AsyncAffect] 预热中（首次加载 py-feat，约 5-10s）...")
                t0 = time.time()
                v = self._extractor.extract(
                    self._warmup_frame,
                    frame_id=-1,
                    person_name="__warmup__",
                )
                elapsed = time.time() - t0
                print(f"[AsyncAffect] 预热完成，耗时 {elapsed:.1f}s  "
                      f"（det_score={v.det_score:.2f}）")
                with self._latest_lock:
                    self._latest_vector = v
            except Exception as e:
                print(f"[AsyncAffect] 预热失败: {type(e).__name__}: {e}")

        # ---------- 3. 标记就绪 ----------
        self._ready.set()
        print("[AsyncAffect] 就绪")

        # ---------- 4. 处理循环 ----------
        last_infer_end = 0.0

        while not self._stop.is_set():
            self._wake.wait(timeout=0.1)
            self._wake.clear()

            if self._stop.is_set():
                break

            now = time.time()
            if now - last_infer_end < self.interval:
                continue

            with self._slot_lock:
                if self._slot.frame is None:
                    continue
                frame = self._slot.frame
                bbox = self._slot.bbox
                person_name = self._slot.person_name
                frame_id = self._slot.frame_id
                self._slot.frame = None

            try:
                t0 = time.time()
                v = self._extractor.extract(
                    frame, bbox=bbox,
                    person_name=person_name,
                    frame_id=frame_id,
                )
                elapsed_ms = (time.time() - t0) * 1000
                self.total_ms += elapsed_ms
                self.total_infers += 1
                last_infer_end = time.time()

                with self._latest_lock:
                    self._latest_vector = v
            except Exception as e:
                print(f"[AsyncAffect] 推理异常: {type(e).__name__}: {e}")
                last_infer_end = time.time()

    # ========================================================
    # 诊断
    # ========================================================

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._extractor is not None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_infers) if self.total_infers > 0 else 0.0
        return {
            "enabled": self.enabled,
            "interval_sec": self.interval,
            "ready": self.is_ready,
            "running": self.is_running,
            "init_error": self._init_error,
            "total_infers": self.total_infers,
            "total_dropped": self.total_dropped,
            "avg_ms": round(avg_ms, 1),
        }

    def reset_stats(self):
        self.total_infers = 0
        self.total_dropped = 0
        self.total_ms = 0.0