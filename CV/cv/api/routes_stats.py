"""GET /stats /health —— 运行统计"""
from __future__ import annotations

from fastapi import APIRouter

from cv.api.deps import (
    get_service, get_uptime, get_counters, incr_request,
)
from cv.schemas import StatsResponse, HealthResponse


router = APIRouter()


@router.get("/stats", response_model=StatsResponse,
            summary="运行统计")
def stats():
    svc = get_service()
    incr_request()
    rows = svc.list_persons()
    counters = get_counters()
    return StatsResponse(
        ok=True,
        service="CV",
        version="0.4.0",
        registered_persons=len(rows),
        total_vectors=svc.matcher.num_vectors,
        yolo_enabled=svc.yolo is not None,
        face_model=svc.cfg.face.model,
        uptime_sec=get_uptime(),
        total_requests=counters.get("requests", 0),
        total_faces_detected=counters.get("faces_detected", 0),
    )


@router.get("/health", response_model=HealthResponse)
def health():
    return HealthResponse(ok=True, status="healthy")