"""POST /vision-mode/enable /disable, GET /vision-mode/status —— 视觉 LLM 模式"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from . import deps


router = APIRouter()


class VisionModeResponse(BaseModel):
    ok: bool = True
    vision_mode: bool = False
    face_enabled: bool = True
    yolo_loaded: bool = False
    annotator_loaded: bool = False
    affect_loaded: bool = False


@router.post("/vision-mode/enable", response_model=VisionModeResponse,
             summary="启用视觉模式（禁用 YOLO/annotator/affect，保留人脸识别）")
def enable_vision_mode():
    result = deps.set_vision_mode(True)
    return VisionModeResponse(**result)


@router.post("/vision-mode/disable", response_model=VisionModeResponse,
             summary="关闭视觉模式（恢复 affect；YOLO 保持用户手动状态）")
def disable_vision_mode():
    result = deps.set_vision_mode(False)
    return VisionModeResponse(**result)


@router.get("/vision-mode/status", response_model=VisionModeResponse,
            summary="查询视觉模式状态")
def status():
    result = deps.vision_mode_status()
    return VisionModeResponse(**result)