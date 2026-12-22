"""Stream ASR 服务入口"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import routes_control, routes_events, routes_devices
from .config import ASR_ROOT, ASSISTANT_ROOT


_logging_initialized = False


def _setup_logging():
    global _logging_initialized
    if _logging_initialized:
        return
    _logging_initialized = True

    log_dir = ASSISTANT_ROOT / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "stream_asr.log"

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024,
                             backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)

    for name in ["uvicorn", "uvicorn.error", "uvicorn.access", "stream"]:
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        if not any(isinstance(h, RotatingFileHandler) for h in logger.handlers):
            logger.addHandler(fh)

    print(f"[Stream] 日志: {log_file}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    _setup_logging()
    print("[Stream] 启动中...")
    yield
    from .api import deps
    deps.stop_session()
    print("[Stream] 已关闭")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Stream ASR Service",
        description="流式语音识别服务（Nemotron 3.5 Streaming）",
        version="0.1.2",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(routes_control.router, tags=["control"])
    app.include_router(routes_events.router, tags=["events"])
    app.include_router(routes_devices.router, tags=["devices"])

    @app.get("/health")
    def health():
        return {"ok": True, "status": "healthy"}

    @app.get("/")
    def root():
        return {
            "service": "Stream ASR",
            "version": "0.1.2",
            "docs": "/docs",
            "endpoints": [
                "POST /start",
                "POST /stop",
                "GET  /status",
                "GET  /events",
                "GET  /devices",
                "GET  /health",
            ],
        }

    return app


app = create_app()