"""SSE 事件流 + 摄像头控制 + 标注图端点"""
from __future__ import annotations

import asyncio
import json
import queue
from typing import AsyncGenerator

import cv2
from fastapi import APIRouter, Query
from fastapi.responses import Response, StreamingResponse

from cv.api.deps import (
    get_camera, get_latest_frame, start_camera, stop_camera,
    subscribe, unsubscribe, subscriber_count, get_annotator,
)


router = APIRouter()


# ============================================================
# SSE 事件流
# ============================================================

@router.get("/events", summary="SSE 实时事件流")
async def events():
    q = subscribe()

    async def gen() -> AsyncGenerator[str, None]:
        hello = {
            "type": "hello",
            "msg": "connected",
            "subscribers": subscriber_count(),
        }
        yield f"data: {json.dumps(hello, ensure_ascii=False)}\n\n"

        loop = asyncio.get_event_loop()
        try:
            while True:
                try:
                    event = await loop.run_in_executor(
                        None, lambda: q.get(timeout=1.0)
                    )
                except queue.Empty:
                    yield ": ping\n\n"
                except RuntimeError:
                    # 2026-12-04：进程退出时线程池已关闭，安静收尾
                    break
                else:
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


# ============================================================
# 摄像头控制
# ============================================================

@router.post("/camera/start", summary="启动摄像头采集")
def camera_start(
    camera_id: int = Query(0),
    width: int = Query(1280),
    height: int = Query(720),
    fps: float = Query(5.0),
):
    ok = start_camera(camera_id=camera_id, width=width, height=height,
                      target_fps=fps)
    return {"ok": ok, "running": ok}


@router.post("/camera/stop", summary="停止摄像头采集")
def camera_stop():
    stop_camera()
    return {"ok": True, "running": False}


@router.get("/camera/status", summary="摄像头状态")
def camera_status():
    cam = get_camera()
    return {
        "running": cam.running if cam else False,
        "frame_id": cam.frame_id if cam else 0,
        "subscribers": subscriber_count(),
    }


# ============================================================
# 快照端点
# ============================================================

@router.get("/snapshot", summary="最新一帧（JPEG）")
def snapshot():
    frame = get_latest_frame()
    if frame is None:
        return Response(status_code=404, content=b"no frame")
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        return Response(status_code=500, content=b"encode failed")
    return Response(content=buf.tobytes(), media_type="image/jpeg")


# ============================================================
# 标注图端点（姿态 / 骨架 / 物体 / 人脸）
# ============================================================

_NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


_PLACEHOLDER_JPG: bytes | None = None


def _placeholder_jpg() -> bytes:
    """还没产出图时给的占位图（深灰底 + 一行 starting...）。

    2026-12-04：CPU 上姿态一帧要十几秒，页面刚打开时四个画面全是 404，
    浏览器显示四张破图，看起来像"YOLO 坏了"。改成 200 + 占位图，
    并带 X-Annotator: not-ready 头，方便排查（真正的就绪状态看 /yolo/status）。
    """
    global _PLACEHOLDER_JPG
    if _PLACEHOLDER_JPG is None:
        img = np.full((180, 320, 3), 34, np.uint8)
        cv2.putText(img, "starting...", (78, 96),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.75, (190, 190, 190), 2)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
        _PLACEHOLDER_JPG = buf.tobytes() if ok else b""
    return _PLACEHOLDER_JPG


def _jpeg_response(jpg: bytes | None):
    """统一的 JPEG 响应构造器"""
    if jpg is None or len(jpg) == 0:
        ph = _placeholder_jpg()
        if ph:
            hdrs = dict(_NO_CACHE_HEADERS)
            hdrs["X-Annotator"] = "not-ready"
            return Response(content=ph, media_type="image/jpeg", headers=hdrs)
        return Response(status_code=404, content=b"not ready yet")
    return Response(
        content=jpg,
        media_type="image/jpeg",
        headers=_NO_CACHE_HEADERS,
    )


@router.get("/snapshot/pose", summary="姿态叠加图（JPEG）")
def snapshot_pose():
    """彩色骨架 + 人体框，用于可视化调试。"""
    w = get_annotator()
    if w is None:
        return Response(status_code=503, content=b"annotator disabled")
    return _jpeg_response(w.get_pose_jpg())


@router.get("/snapshot/skeleton", summary="骨架图（黑底白骨架，controlnet-openpose 兼容）")
def snapshot_skeleton():
    """纯骨架图，可直接作为 controlnet-openpose 的参考图。"""
    w = get_annotator()
    if w is None:
        return Response(status_code=503, content=b"annotator disabled")
    return _jpeg_response(w.get_skeleton_jpg())


@router.get("/snapshot/objects", summary="物体检测图（JPEG）")
def snapshot_objects():
    """YOLO 物体检测（COCO 80 类），用于 LLM 描述场景。"""
    w = get_annotator()
    if w is None:
        return Response(status_code=503, content=b"annotator disabled")
    return _jpeg_response(w.get_objects_jpg())

@router.get("/snapshot/hands", summary="手部骨架图（JPEG）")
def snapshot_hands():
    """手部关键点叠加图，用于观察手部姿态。"""
    w = get_annotator()
    if w is None:
        return Response(status_code=503, content=b"annotator disabled")
    return _jpeg_response(w.get_hands_jpg())

@router.get("/snapshot/faces", summary="人脸检测图（JPEG）")
def snapshot_faces():
    """人脸框 + 属性（性别/年龄/检测分）。"""
    w = get_annotator()
    if w is None:
        return Response(status_code=503, content=b"annotator disabled")
    return _jpeg_response(w.get_faces_jpg())