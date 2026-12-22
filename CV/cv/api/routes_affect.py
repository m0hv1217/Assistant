"""POST /affect/rate —— 运行时调整表情分析采样间隔（LLM 忙时降频用）"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from . import deps


router = APIRouter()


class AffectRateRequest(BaseModel):
    mode: str = "set"              # set | slow | restore
    interval_sec: float | None = None


class AffectRateResponse(BaseModel):
    ok: bool = True
    mode: str = "set"
    interval_sec: float = 0.0
    base_interval_sec: float = 0.0
    worker: bool = False
    reason: str = ""


@router.get("/affect/stats", summary="表情分析运行统计（推理次数与平均耗时）")
def affect_stats():
    return deps.affect_stats()


@router.post("/affect/rate", response_model=AffectRateResponse,
             summary="调整表情分析采样间隔（slow=LLM 忙时降频，restore=回配置档位）")
def set_rate(req: AffectRateRequest):
    if req.mode == "slow":
        interval, restore = (req.interval_sec or 10.0), False
    elif req.mode == "restore":
        interval, restore = None, True
    else:
        interval, restore = req.interval_sec, False

    result = deps.set_affect_rate(interval, restore=restore)
    return AffectRateResponse(mode=req.mode,
                              ok=bool(result.get("ok", False)),
                              interval_sec=float(result.get("interval_sec", 0.0)),
                              base_interval_sec=float(result.get("base_interval_sec", 0.0)),
                              worker=bool(result.get("worker", False)),
                              reason=str(result.get("reason", "")))
