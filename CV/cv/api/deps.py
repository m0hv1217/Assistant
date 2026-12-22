"""FastAPI 依赖：全局单例 + 摄像头 + SSE 订阅者 + 标注器 + YOLO 动态启停 + 视觉模式

对外提供的功能：
    1. FaceService 单例（get_service / reset_service）
    2. 摄像头控制（start_camera / stop_camera / get_camera / get_latest_frame）
    3. 标注器（get_annotator / start_annotator / stop_annotator）
    4. YOLO 动态启停（enable_yolo_runtime / disable_yolo_runtime / yolo_runtime_status）
    5. **视觉模式**（set_vision_mode / vision_mode_status）
       —— 供 Controller 在启动视觉 LLM 时调用，释放显存给 LLM 用
    6. SSE 订阅者（subscribe / unsubscribe / subscriber_count）
    7. 计数器（incr_* / get_* / get_uptime）
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Optional

import numpy as np

from cv.camera import CameraWorker
from cv.face.service import FaceService

_service: Optional[FaceService] = None
_camera: Optional[CameraWorker] = None
_annotator = None
_start_time: float = time.time()
_counters = {"requests": 0, "faces_detected": 0, "frames": 0}
_lock = threading.Lock()
_subscribers: list = []


# ============================================================
# FaceService 单例
# ============================================================

def get_service() -> FaceService:
    global _service
    if _service is None:
        _service = FaceService()
    return _service


def reset_service():
    global _service
    if _service is not None:
        _service.reload()


# ============================================================
# 摄像头
# ============================================================

def _camera_callback(frame: np.ndarray, frame_id: int):
    svc = get_service()
    try:
        result = svc.detect_all(frame, frame_id=frame_id)
    except Exception as e:
        print(f"[Camera] 检测异常: {e}")
        return

    incr_frame()
    incr_faces(len(result["faces"]))

    event = {
        "type": "frame",
        "frame_id": frame_id,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "faces": result["faces"],
        "persons": result["persons"],
        "affect": result.get("affect"),
        "affect_age_sec": result.get("affect_age_sec"),
    }
    _broadcast(event)


def start_camera(camera_id: int = 0, width: int = 1280, height: int = 720,
                 target_fps: float = 5.0) -> bool:
    global _camera
    if _camera and _camera.running:
        return True
    _camera = CameraWorker(camera_id=camera_id, width=width, height=height,
                           target_fps=target_fps, callback=_camera_callback)
    return _camera.start()


def stop_camera():
    global _camera
    if _camera:
        _camera.stop()
        _camera = None


def get_camera() -> Optional[CameraWorker]:
    return _camera


def get_latest_frame() -> Optional[np.ndarray]:
    return _camera.last_frame if _camera else None


# ============================================================
# 标注器（姿态 / 物体 / 人脸图）
# ============================================================

def get_annotator():
    return _annotator


def start_annotator(cfg=None):
    """启动标注器（后台线程，1 Hz 更新标注图）

    幂等：已在运行时直接返回现有实例。
    失败时返回 None（不抛异常）。

    注意：本函数返回非 None **只表示线程起来了**，
          不保证内部各模型（YOLO-pose / object / MediaPipe）都加载成功。
          详细加载状态可通过 annotator.stats() 查询。
    """
    global _annotator
    if _annotator is not None:
        return _annotator
    try:
        from cv.render.annotator import AnnotationWorker
        _annotator = AnnotationWorker(cfg)
        _annotator.start()
    except Exception as e:
        print(f"[Annotator] 启动失败: {type(e).__name__}: {e}")
        _annotator = None
    return _annotator


def stop_annotator():
    """停止标注器并清空单例"""
    global _annotator
    if _annotator is not None:
        try:
            _annotator.stop()
        except Exception:
            pass
        _annotator = None


# ============================================================
# YOLO 动态启停
# ============================================================
#
# 语义说明（重要）：
#   YOLO 系统有**两个独立子系统**，可以单独成功/失败：
#
#       1) YOLO 人体检测（svc.yolo）
#          - 供 detect_all() 使用
#          - 让 SSE 事件的 persons 字段非空
#          - 不依赖 annotator
#
#       2) annotator（姿态 / 物体 / 人脸可视化）
#          - 供 /snapshot/pose|skeleton|objects|faces 使用
#          - 内部含 3 个子模型：YOLO-pose / YOLO-object / MediaPipe-Hands
#          - 任一子模型失败不影响其他（见 annotator.py 的容错加载）
#          - 不依赖 svc.yolo
#
#   用户点「启动 YOLO」时，同时尝试启动两者。
#
#   与前端（CV webui.py）的契约：
#       /yolo/status → {yolo_person: bool, annotator: bool}
#       前端**只看这两个独立字段**，不依赖 ok 字段。
#
# ============================================================

def enable_yolo_runtime() -> bool:
    """
    动态启用 YOLO：
      1. 让 FaceService 加载 YOLO 人体检测
      2. 临时打开 pose/objects 配置（兼容 yaml 默认关闭的场景）
      3. 启动 annotator（姿态 + 物体 + 人脸可视化）

    返回：**至少一个子系统成功**时为 True（`or` 语义）。
         详细状态请调 yolo_runtime_status()。
    """
    svc = get_service()

    # 1. YOLO 人体检测
    ok_person = svc.enable_yolo()

    # 2. 临时打开配置开关
    svc.cfg.pose.enable = True
    svc.cfg.objects.enable = True

    # 3. 启动 annotator（复用 start_annotator，避免重复逻辑）
    worker = start_annotator(svc.cfg)
    ok_annotator = worker is not None

    # 4. 日志（让启动结果可观测）
    print(f"[Deps] enable_yolo_runtime: "
          f"person={ok_person}, annotator={ok_annotator}")

    # 5. `or` 语义：至少一部分成功即返回 True
    return ok_person or ok_annotator


def disable_yolo_runtime():
    """动态禁用 YOLO（卸载 annotator + 人体检测 + 恢复配置）

    与 enable_yolo_runtime 完全对称：
      - 停 annotator
      - 卸 YOLO 人体检测
      - 恢复 cfg.pose.enable / cfg.objects.enable 为 False
    """
    svc = get_service()

    # 1. 停止 annotator
    stop_annotator()

    # 2. 卸载 YOLO 人体检测
    svc.disable_yolo()

    # 3. 恢复配置（与 enable 对称）
    svc.cfg.pose.enable = False
    svc.cfg.objects.enable = False

    print("[Deps] disable_yolo_runtime: 已完成")


def yolo_runtime_status() -> dict:
    """返回 YOLO 当前运行状态（供 /yolo/status 使用）

    字段（保持向后兼容，**不新增字段**，因为 routes_yolo.py 的
    Pydantic 模型是固定字段）：

        yolo_person: bool —— YOLO 人体检测是否加载
        annotator:   bool —— 标注器（姿态/物体/人脸可视化）是否运行
    """
    svc = get_service()
    return {
        "yolo_person": svc.yolo is not None,
        "annotator": _annotator is not None,
    }


# ============================================================
# 视觉模式（Vision LLM 模式）
# ============================================================
#
# 用户场景：使用有视觉功能的 LLM（Qwen3-VL / MiniCPM-V 等）时，
#           需要释放 CV 服务的显存和计算资源：
#             - 禁用 YOLO 人体检测
#             - 停止 annotator（姿态 / 物体 / 人脸可视化）
#             - 禁用 affect（py-feat，占 ~1.5GB 显存）
#           **保留人脸识别**（这是构建提示词的基础）
#
# 释放出来的显存给视觉 LLM 用（4GB 是硬上限）。
#
# 与 Controller 的契约：
#   Controller 启动时若检测到 --vision-llm 参数：
#       POST http://<cv_base>/vision-mode/enable
#   退出时（可选）：
#       POST http://<cv_base>/vision-mode/disable
#
# ============================================================

def disable_affect_runtime() -> bool:
    """禁用 affect worker（视觉模式用，节省显存）

    返回 True 表示"现在 affect 是禁用的"（无论之前是不是）。
    """
    global _service
    if _service is None:
        # 服务未初始化，视为已禁用
        return True

    if _service.affect_worker is not None:
        try:
            _service.affect_worker.stop()
        except Exception as e:
            print(f"[Deps] affect stop 异常: {type(e).__name__}: {e}")
        _service.affect_worker = None

    # 从配置上关掉，避免被后续误启用
    _service.cfg.affect.enable = False
    print("[Deps] affect 已禁用（视觉模式）")
    return True


def enable_affect_runtime() -> bool:
    """恢复 affect worker

    返回 True 表示 affect 正在运行。
    """
    global _service
    if _service is None:
        return False

    if _service.affect_worker is not None:
        return True  # 已经启用

    _service.cfg.affect.enable = True
    try:
        _service._init_affect_worker()
    except Exception as e:
        print(f"[Deps] affect 启用失败: {type(e).__name__}: {e}")
        return False

    ok = _service.affect_worker is not None
    print(f"[Deps] affect 已{'恢复' if ok else '恢复失败'}")
    return ok


# ---- affect 采样间隔（LLM 忙时错峰用）----
_AFFECT_BASE_INTERVAL: float | None = None


def set_affect_rate(interval_sec: float | None = None,
                    restore: bool = False) -> dict:
    """临时调整 affect 采样间隔；restore=True 时回到配置档位。

    基准值只在第一次调用时从配置算一次，避免"降频后 restore 回错值"。
    """
    global _service, _AFFECT_BASE_INTERVAL
    if _service is None:
        return {"ok": False, "interval_sec": 0.0, "base_interval_sec": 0.0,
                "worker": False, "reason": "service_not_ready"}

    if _AFFECT_BASE_INTERVAL is None:
        _AFFECT_BASE_INTERVAL = _service.cfg.affect.resolved_interval_sec()
    base = float(_AFFECT_BASE_INTERVAL)

    if restore or interval_sec is None:
        target = base
    else:
        target = max(0.5, min(60.0, float(interval_sec)))

    worker = getattr(_service, "affect_worker", None)
    if worker is None:
        return {"ok": True, "interval_sec": target, "base_interval_sec": base,
                "worker": False, "reason": "worker_not_running"}

    try:
        worker.interval = target
    except Exception as e:
        return {"ok": False, "interval_sec": base, "base_interval_sec": base,
                "worker": True, "reason": f"{type(e).__name__}: {e}"}

    print(f"[Deps] affect 采样间隔 → {target}s（基准 {base}s）")
    return {"ok": True, "interval_sec": target, "base_interval_sec": base,
            "worker": True, "reason": ""}


def affect_stats() -> dict:
    """affect worker 的运行统计（推理次数/平均耗时/是否就绪）。"""
    global _service
    if _service is None:
        return {"ok": False, "reason": "service_not_ready"}
    w = getattr(_service, "affect_worker", None)
    if w is None:
        return {"ok": True, "worker": None, "device": _service.cfg.affect.device}
    out = {"ok": True, "device": _service.cfg.affect.device}
    try:
        out.update(w.stats())
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def set_vision_mode(enable: bool) -> dict:
    """切换 CV 视觉模式（供 Controller 在启动时调用）

    enable=True（视觉 LLM 模式）：
        - 禁用 YOLO 人体检测
        - 停止 annotator
        - 禁用 affect（py-feat）
        - **保留人脸识别**（构建 prompt 的基础）

    enable=False（恢复正常）：
        - 恢复 affect（默认开启）
        - 不主动恢复 YOLO（保持用户手动状态）

    返回：
        状态字典（供 routes_vision.py 的 Pydantic 模型构造响应）
    """
    svc = get_service()

    if enable:
        # 1. 卸载 YOLO 人体检测
        svc.disable_yolo()
        # 2. 停止 annotator
        stop_annotator()
        # 3. 禁用 affect
        disable_affect_runtime()
        # 4. 恢复 config 开关（避免被误用）
        svc.cfg.yolo.enable = False
        svc.cfg.pose.enable = False
        svc.cfg.objects.enable = False

        print("[Deps] ========================================")
        print("[Deps] 视觉模式已启用")
        print("[Deps]   人脸识别：保留")
        print("[Deps]   YOLO：已禁用")
        print("[Deps]   annotator：已停止")
        print("[Deps]   affect：已禁用")
        print("[Deps] ========================================")

        return {
            "ok": True,
            "vision_mode": True,
            "face_enabled": True,
            "yolo_loaded": False,
            "annotator_loaded": False,
            "affect_loaded": False,
        }
    else:
        # 1. 恢复 affect
        enable_affect_runtime()
        svc.cfg.affect.enable = True
        # 2. 不主动恢复 YOLO（用户手动控制）

        print("[Deps] 视觉模式已关闭（affect 恢复，YOLO 保持用户状态）")

        return {
            "ok": True,
            "vision_mode": False,
            "face_enabled": True,
            "yolo_loaded": svc.yolo is not None,
            "annotator_loaded": _annotator is not None,
            "affect_loaded": svc.affect_worker is not None,
        }


def vision_mode_status() -> dict:
    """查询当前视觉模式状态

    判定逻辑：YOLO / annotator / affect 都关时，视为视觉模式。
    """
    svc = get_service()
    is_vision = (
        svc.yolo is None
        and _annotator is None
        and svc.affect_worker is None
    )
    return {
        "ok": True,
        "vision_mode": is_vision,
        "face_enabled": True,   # 人脸识别永远开启
        "yolo_loaded": svc.yolo is not None,
        "annotator_loaded": _annotator is not None,
        "affect_loaded": svc.affect_worker is not None,
    }


# ============================================================
# SSE 订阅者
# ============================================================

def _broadcast(event: dict):
    with _lock:
        subs = list(_subscribers)
    for q in subs:
        try:
            q.put_nowait(event)
        except queue.Full:
            pass


def subscribe() -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=64)
    with _lock:
        _subscribers.append(q)
    print(f"[SSE] 新订阅者，当前 {len(_subscribers)} 个")
    return q


def unsubscribe(q: queue.Queue):
    with _lock:
        if q in _subscribers:
            _subscribers.remove(q)
    print(f"[SSE] 取消订阅，当前 {len(_subscribers)} 个")


def subscriber_count() -> int:
    with _lock:
        return len(_subscribers)


# ============================================================
# 计数器
# ============================================================

def incr_request(n: int = 1):
    _counters["requests"] += n


def incr_faces(n: int):
    _counters["faces_detected"] += n


def incr_frame(n: int = 1):
    _counters["frames"] += n


def get_counters() -> dict:
    return dict(_counters)


def get_uptime() -> float:
    return time.time() - _start_time