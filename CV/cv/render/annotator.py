"""背景标注器 —— 定期对最新帧做姿态/物体/人脸/手部检测，缓存标注图

设计要点：
    - 后台线程，1 Hz 更新
    - 惰性加载模型：YOLO-pose / YOLO-object / MediaPipe-Hands 各自独立
    - 任一模型加载失败不影响其他模型
    - MediaPipe-Hands 加载失败时（如 protobuf 兼容问题），
      仅「手部骨架图」不可用，姿态/物体/人脸仍正常

已知问题：
    - MediaPipe 依赖 TensorFlow，TF 需要 protobuf 4.x
    - 当前环境 protobuf 3.20.3（被 onnx 系列锁住，不能升级）
    - 所以 MediaPipe 无法加载 → 手部检测自动禁用
    - 该模块**必须避免在模块顶层 import mediapipe**，
      否则整个 annotator 会因 ImportError 挂掉
"""
from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Optional

import cv2
import numpy as np

from cv.config import CVConfig, load_config

if TYPE_CHECKING:
    # 仅用于类型标注（mypy 等），运行时不执行。
    # 直接顶层 import 会触发 mediapipe → tensorflow → protobuf 兼容问题，
    # 导致整个 annotator 模块无法加载，进而让 YOLO-pose/object 一起废掉。
    from cv.person.hand_detector import HandResult


class AnnotationWorker:
    """后台线程：1 Hz 更新姿态/物体/人脸/手部标注图"""

    def __init__(self, config: Optional[CVConfig] = None):
        self.cfg = config or load_config()

        self._lock = threading.Lock()
        self._latest_pose_jpg: Optional[bytes] = None
        self._latest_skeleton_jpg: Optional[bytes] = None
        self._latest_objects_jpg: Optional[bytes] = None
        self._latest_faces_jpg: Optional[bytes] = None
        self._latest_hands_jpg: Optional[bytes] = None

        self._pose_det = None
        self._object_det = None
        self._hand_det = None

        # MediaPipe 加载状态（只尝试一次）
        self._hand_det_attempted = False
        self._hand_load_error: str = ""

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.total_updates = 0
        self.last_error = ""

    # ========================================================
    # 生命周期
    # ========================================================

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="AnnotationWorker",
        )
        self._thread.start()
        print("[Annotator] 已启动")

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        if self._hand_det is not None:
            try:
                self._hand_det.close()
            except Exception:
                pass
        print("[Annotator] 已停止")

    # ========================================================
    # 主循环
    # ========================================================

    def _loop(self):
        # ---- 1. 加载 YOLO-pose ----
        try:
            if self.cfg.pose.enable:
                from cv.person.pose_detector import YoloPoseDetector
                self._pose_det = YoloPoseDetector(self.cfg)
                print("[Annotator] YOLO-pose 已加载")
        except Exception as e:
            print(f"[Annotator] YOLO-pose 加载失败: {type(e).__name__}: {e}")

        # ---- 2. 加载 YOLO-object ----
        try:
            if self.cfg.objects.enable:
                from cv.person.object_detector import YoloObjectDetector
                self._object_det = YoloObjectDetector(self.cfg)
                print("[Annotator] YOLO-object 已加载")
        except Exception as e:
            print(f"[Annotator] YOLO-object 加载失败: {type(e).__name__}: {e}")

        # ---- 3. 尝试加载 MediaPipe-Hands（失败不影响其他）----
        self._try_load_hand_detector()

        # ---- 4. 至少一个模型可用才继续 ----
        if (self._pose_det is None
                and self._object_det is None
                and self._hand_det is None):
            print("[Annotator] 没有任何模型可用，退出")
            return

        # ---- 5. 拿依赖 ----
        try:
            from cv.api import deps
        except Exception as e:
            print(f"[Annotator] 无法导入 cv.api.deps: {type(e).__name__}: {e}")
            return

        # ---- 6. 循环 ----
        pose_interval = self.cfg.pose.interval_sec
        object_interval = self.cfg.objects.interval_sec
        last_pose = 0.0
        last_object = 0.0
        last_face = 0.0

        while not self._stop.is_set():
            time.sleep(0.1)

            frame = deps.get_latest_frame()
            if frame is None:
                continue

            now = time.time()

            # ---- 姿态 + 手部 ----
            # 2026-12-04：CPU 上 pose 一帧要 13–20 秒（日志里的
            # "1/1 [00:20<00:00, 20.50s/it]" 与 "NMS time limit 2.050s exceeded"
            # 就是它）。原来每轮循环都先跑 pose，物体图被永久饿死，
            # 页面 /snapshot/objects 一直 404。改成一轮只挑一个模型跑。
            did_heavy = False
            if self._pose_det is not None and (now - last_pose) >= pose_interval:
                try:
                    self._do_pose_and_hands(frame)
                    last_pose = now
                    self.total_updates += 1
                    did_heavy = True
                except Exception as e:
                    self.last_error = f"pose: {type(e).__name__}: {e}"

            # ---- 物体（姿态刚跑过就这轮跳过，让出时间）----
            if (not did_heavy
                    and self._object_det is not None
                    and (now - last_object) >= object_interval):
                try:
                    objs = self._object_det.detect(frame)
                    vis = self._object_det.draw(frame, objs)
                    with self._lock:
                        self._latest_objects_jpg = self._encode(vis)
                    last_object = now
                    self.total_updates += 1
                except Exception as e:
                    self.last_error = f"objects: {type(e).__name__}: {e}"

            # ---- 人脸 ----
            if (now - last_face) >= 1.0:
                try:
                    svc = deps.get_service()
                    faces_raw = svc.detector.detect(frame)
                    vis = frame.copy()
                    for f in faces_raw:
                        x1, y1, x2, y2 = f.bbox
                        color = (0, 200, 0) if f.is_live else (0, 0, 220)
                        cv2.rectangle(vis, (x1, y1), (x2, y2), color, 2)
                        tag = f"{f.gender} {f.age}y {f.det_score:.2f}"
                        cv2.putText(vis, tag, (x1 + 4, max(16, y1 - 6)),
                                    cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                                    (255, 255, 255), 1)
                    with self._lock:
                        self._latest_faces_jpg = self._encode(vis)
                    last_face = now
                except Exception as e:
                    self.last_error = f"faces: {type(e).__name__}: {e}"

    # ========================================================
    # 姿态 + 手部 处理（从 _loop 抽出）
    # ========================================================

    def _do_pose_and_hands(self, frame: np.ndarray):
        """处理一帧：姿态检测 + 手部检测 + 叠加 + 编码"""
        poses = self._pose_det.detect(frame)

        # 1. 姿态叠加图
        pose_overlay = self._pose_det.draw_overlay(frame, poses)

        # 2. 纯骨架图
        skeleton_canvas = self._pose_det.draw_skeleton_only(
            frame.shape, poses,
        )

        # 3. 手部检测（仅在 MediaPipe 加载成功时）
        all_hands = []
        if self._hand_det is not None and poses:
            all_hands = self._detect_hands_in_poses(frame, poses)

        # 4. 叠加手部骨架
        if all_hands and self._hand_det is not None:
            # 4a. 彩色版：加到姿态图上
            pose_overlay = self._hand_det.draw_overlay(
                pose_overlay, all_hands,
            )
            # 4b. 单色版：加到骨架图上
            hand_skeleton = self._hand_det.draw_skeleton_only(
                frame.shape, all_hands,
            )
            mask = hand_skeleton.sum(axis=2) > 0
            skeleton_canvas[mask] = hand_skeleton[mask]

        # 5. 手部独立图
        hands_jpg = None
        if all_hands and self._hand_det is not None:
            hands_vis = frame.copy()
            hands_vis = self._hand_det.draw_overlay(hands_vis, all_hands)
            hands_jpg = self._encode(hands_vis)

        # 6. 存
        with self._lock:
            self._latest_pose_jpg = self._encode(pose_overlay)
            self._latest_skeleton_jpg = self._encode(skeleton_canvas)
            if hands_jpg is not None:
                self._latest_hands_jpg = hands_jpg

    def _detect_hands_in_poses(self, frame: np.ndarray, poses) -> list:
        """对每个人体姿态的左右手腕区域裁剪，做手部检测。

        返回的 HandResult 的 landmarks 已映射回全图归一化坐标。
        """
        h, w = frame.shape[:2]
        all_hands = []

        for p in poses:
            for wrist_idx in (9, 10):   # COCO 17 点里 9/10 是左右手腕
                if wrist_idx >= p.keypoints.shape[0]:
                    continue
                kp = p.keypoints[wrist_idx]
                if kp[2] < self._pose_det.KP_CONF_THRESHOLD:
                    continue

                wx, wy = int(kp[0]), int(kp[1])

                # 裁剪手腕周围区域
                pad = 120
                x1 = max(0, wx - pad)
                y1 = max(0, wy - pad)
                x2 = min(w, wx + pad)
                y2 = min(h, wy + pad)
                if x2 - x1 < 40 or y2 - y1 < 40:
                    continue

                roi = frame[y1:y2, x1:x2]
                hands_in_roi = self._hand_det.detect(roi)

                # ROI 坐标 → 全图归一化坐标
                for hand in hands_in_roi:
                    lm = hand.landmarks.copy()
                    lm[:, 0] = (lm[:, 0] * (x2 - x1) + x1) / w
                    lm[:, 1] = (lm[:, 1] * (y2 - y1) + y1) / h
                    hand.landmarks = lm
                    all_hands.append(hand)

        return all_hands

    # ========================================================
    # MediaPipe 手部检测：延迟 + 容错加载
    # ========================================================

    def _try_load_hand_detector(self):
        """尝试加载 MediaPipe 手部检测器。

        - 只尝试一次
        - 失败不抛出，仅打印警告
        - 失败后 self._hand_det 保持 None，_do_pose_and_hands 会跳过手部
        """
        if self._hand_det_attempted:
            return
        self._hand_det_attempted = True

        try:
            from cv.person.hand_detector import MediaPipeHandDetector
            self._hand_det = MediaPipeHandDetector(
                max_num_hands=2,
                model_complexity=0,
            )
            print("[Annotator] MediaPipe-Hands 已加载（手部检测可用）")
        except Exception as e:
            self._hand_load_error = f"{type(e).__name__}: {e}"
            self._hand_det = None
            print(f"[Annotator] MediaPipe-Hands 未启用: {self._hand_load_error}")
            print("[Annotator]   提示：这不影响姿态/物体/人脸检测，")
            print("[Annotator]         仅「手部骨架图」不可用")

    # ========================================================
    # 编码
    # ========================================================

    @staticmethod
    def _encode(img: np.ndarray, quality: int = 75) -> bytes:
        ok, buf = cv2.imencode(".jpg", img,
                               [cv2.IMWRITE_JPEG_QUALITY, quality])
        return buf.tobytes() if ok else b""

    # ========================================================
    # 访问器
    # ========================================================

    def get_pose_jpg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_pose_jpg

    def get_skeleton_jpg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_skeleton_jpg

    def get_objects_jpg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_objects_jpg

    def get_faces_jpg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_faces_jpg

    def get_hands_jpg(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_hands_jpg

    # ========================================================
    # 加载状态（供 /yolo/status 查询）
    # ========================================================

    @property
    def pose_loaded(self) -> bool:
        return self._pose_det is not None

    @property
    def object_loaded(self) -> bool:
        return self._object_det is not None

    @property
    def hand_loaded(self) -> bool:
        return self._hand_det is not None

    @property
    def hand_load_error(self) -> str:
        return self._hand_load_error

    def stats(self) -> dict:
        return {
            "running": self._thread is not None and self._thread.is_alive(),
            "total_updates": self.total_updates,
            "last_error": self.last_error,

            # 模型加载状态（新增）
            "pose_loaded": self._pose_det is not None,
            "object_loaded": self._object_det is not None,
            "hand_loaded": self._hand_det is not None,
            "hand_load_error": self._hand_load_error,

            # 图就绪状态
            "pose_ready": self._latest_pose_jpg is not None,
            "skeleton_ready": self._latest_skeleton_jpg is not None,
            "objects_ready": self._latest_objects_jpg is not None,
            "faces_ready": self._latest_faces_jpg is not None,
            "hands_ready": self._latest_hands_jpg is not None,
        }