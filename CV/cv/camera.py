"""后台摄像头采集线程（含自动重连）"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

import cv2
import numpy as np


class CameraWorker:
    """持续从摄像头采集帧，调用 callback(frame, frame_id)。

    自动重连：连续读取失败达阈值后释放设备并尝试重开，
    采用指数退避（1s → 2s → 4s ... 最多 30s），最多重试 10 次。
    """

    MAX_CONSECUTIVE_FAIL = 30     # 连续失败阈值
    MAX_REOPEN_ATTEMPTS = 10      # 最多重开次数

    def __init__(self, camera_id: int = 0, width: int = 1280,
                 height: int = 720, target_fps: float = 5.0,
                 callback: Optional[Callable[[np.ndarray, int], None]] = None):
        self.camera_id = camera_id
        self.width = width
        self.height = height
        self.target_fps = target_fps
        self.callback = callback

        self._cap: Optional[cv2.VideoCapture] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._cap_lock = threading.Lock()      # 保护 _cap
        self._frame_lock = threading.Lock()    # 保护 _last_frame / _frame_id

        self._last_frame: Optional[np.ndarray] = None
        self._frame_id = 0
        self._errors = 0
        self._reopen_count = 0                  # 统计重连次数

    # ------------------------------------------------------------------
    # 打开/关闭设备
    # ------------------------------------------------------------------
    def _open_capture(self) -> Optional[cv2.VideoCapture]:
        """尝试打开摄像头（先 DSHOW 再回退），返回 cap 或 None"""
        cap = cv2.VideoCapture(self.camera_id, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(self.camera_id)
        if not cap.isOpened():
            cap.release()
            return None
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        return cap

    def _release_capture(self):
        with self._cap_lock:
            if self._cap is not None:
                try:
                    self._cap.release()
                except Exception:
                    pass
                self._cap = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True

        cap = self._open_capture()
        if cap is None:
            print(f"[Camera] 无法打开摄像头 #{self.camera_id}")
            return False

        with self._cap_lock:
            self._cap = cap

        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="CameraWorker")
        self._thread.start()
        print(f"[Camera] 已启动 #{self.camera_id}")
        return True

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._release_capture()
        print(f"[Camera] 已停止（重连 {self._reopen_count} 次）")

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _loop(self):
        interval = 1.0 / max(0.1, self.target_fps)
        consecutive_fail = 0
        reopen_attempts = 0

        while not self._stop.is_set():
            t0 = time.time()

            # ---------- 检查设备状态 ----------
            with self._cap_lock:
                cap_ok = self._cap is not None and self._cap.isOpened()
                cap = self._cap

            if not cap_ok:
                if reopen_attempts >= self.MAX_REOPEN_ATTEMPTS:
                    print(f"[Camera] 重开失败 {self.MAX_REOPEN_ATTEMPTS} 次，"
                          f"采集线程退出")
                    break

                reopen_attempts += 1
                wait = min(2 ** reopen_attempts, 30)
                print(f"[Camera] 尝试重开 "
                      f"({reopen_attempts}/{self.MAX_REOPEN_ATTEMPTS})，"
                      f"等待 {wait}s")

                # 可被打断的等待
                for _ in range(int(wait * 2)):
                    if self._stop.is_set():
                        return
                    time.sleep(0.5)

                new_cap = self._open_capture()
                if new_cap is None:
                    continue
                with self._cap_lock:
                    self._cap = new_cap
                self._reopen_count += 1
                print(f"[Camera] 重开成功（累计 {self._reopen_count} 次）")
                consecutive_fail = 0
                reopen_attempts = 0
                continue

            # ---------- 读取一帧 ----------
            ret, frame = cap.read()

            if not ret:
                consecutive_fail += 1
                self._errors = consecutive_fail
                if consecutive_fail >= self.MAX_CONSECUTIVE_FAIL:
                    print(f"[Camera] 连续 {consecutive_fail} 次读取失败，"
                          f"释放设备并重开")
                    self._release_capture()
                    consecutive_fail = 0
                else:
                    time.sleep(0.05)
                continue

            # 成功
            consecutive_fail = 0
            self._errors = 0
            reopen_attempts = 0

            with self._frame_lock:
                self._last_frame = frame
                self._frame_id += 1
                fid = self._frame_id

            if self.callback is not None:
                try:
                    self.callback(frame, fid)
                except Exception as e:
                    print(f"[Camera] callback 异常: {e}")

            sleep = interval - (time.time() - t0)
            if sleep > 0:
                time.sleep(sleep)

    # ------------------------------------------------------------------
    # 访问器
    # ------------------------------------------------------------------
    @property
    def last_frame(self) -> Optional[np.ndarray]:
        with self._frame_lock:
            return None if self._last_frame is None else self._last_frame.copy()

    @property
    def frame_id(self) -> int:
        with self._frame_lock:
            return self._frame_id

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def reopen_count(self) -> int:
        return self._reopen_count