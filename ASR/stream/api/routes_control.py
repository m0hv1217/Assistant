"""POST /start /stop, GET /status"""
from __future__ import annotations

from fastapi import APIRouter

from ..config import StreamConfig
from . import deps
from ..schemas import (StartRequest, StartResponse, StopResponse,
                       StatusResponse)


router = APIRouter()


@router.post("/start", response_model=StartResponse,
             summary="启动流式识别会话")
def start(req: StartRequest):
    # 每次请求新建配置，避免上一次的 model / language 等字段污染本次
    cfg = StreamConfig()
    try:
        session = deps.start_session(
            cfg,
            source=req.source,
            device_id=req.device_id,
            model=req.model,
            language=req.language,      # ← 传入语言
            phone_url=req.phone_url,    # ← source=phone 时手机 PCM 流地址
        )
        return StartResponse(
            ok=True,
            session_id=session.session_id,
            model=session.model,
            source=session.source,
            language=session.language,  # ← 回显
            message="会话已启动",
        )
    except Exception as e:
        return StartResponse(ok=False, message=f"启动失败: {e}")


@router.post("/stop", response_model=StopResponse,
             summary="停止流式识别会话")
def stop():
    ok = deps.stop_session()
    return StopResponse(ok=ok, message="已停止" if ok else "无活动会话")


@router.get("/status", response_model=StatusResponse,
            summary="会话状态")
def status():
    s = deps.get_session()
    if s is None:
        return StatusResponse(running=False)
    return StatusResponse(
        running=s.running,
        session_id=s.session_id,
        model=s.model,
        source=s.source,
        language=s.language,        # ← 回显
        seq=s.engine.seq,
        subscribers=s.subscriber_count,
    )