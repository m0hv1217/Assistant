"""POST /yolo/start /yolo/stop, GET /yolo/status —— 动态启停 YOLO"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from . import deps


router = APIRouter()


class YoloStatusResponse(BaseModel):
    ok: bool = True
    yolo_person: bool = False
    annotator: bool = False
    # 2026-12-04：把标注器的内部状态透出来。原来只有三个开关，
    # 页面看到"姿态/骨架/物体全是 404"却查不出原因（到底是模型没加载、
    # 还是这一帧还没跑完、还是报错了），只能翻日志。
    stats: dict | None = None


def _annotator_stats() -> dict | None:
    w = deps.get_annotator()
    if w is None:
        return None
    try:
        return w.stats()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


@router.post("/yolo/start", response_model=YoloStatusResponse,
             summary="动态启用 YOLO（人体 + 姿态 + 物体）")
def yolo_start():
    ok = deps.enable_yolo_runtime()
    status = deps.yolo_runtime_status()
    return YoloStatusResponse(ok=ok, stats=_annotator_stats(), **status)


@router.post("/yolo/stop", response_model=YoloStatusResponse,
             summary="动态禁用 YOLO")
def yolo_stop():
    deps.disable_yolo_runtime()
    return YoloStatusResponse(ok=True, yolo_person=False, annotator=False, stats=None)


@router.get("/yolo/status", response_model=YoloStatusResponse,
            summary="YOLO 运行状态")
def yolo_status():
    status = deps.yolo_runtime_status()
    return YoloStatusResponse(ok=True, stats=_annotator_stats(), **status)