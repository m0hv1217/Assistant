"""API 路由汇总"""
from fastapi import APIRouter

from . import (
    routes_affect,        # ← 新增（采样档位）
    routes_manage,
    routes_recognize,
    routes_register,
    routes_stats,
    routes_stream,
    routes_vision,        # ← 新增
    routes_yolo,
    webui,
)


def build_router() -> APIRouter:
    router = APIRouter()
    router.include_router(webui.router)
    router.include_router(routes_stats.router)
    router.include_router(routes_recognize.router)
    router.include_router(routes_register.router)
    router.include_router(routes_manage.router)
    router.include_router(routes_stream.router)
    router.include_router(routes_affect.router)   # ← 新增（采样档位）
    router.include_router(routes_vision.router)   # ← 新增
    router.include_router(routes_yolo.router)
    return router