"""GET /events —— SSE 流式事件（会话未启动时保持连接）"""
from __future__ import annotations

import asyncio
import json
import queue
from typing import AsyncGenerator

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from . import deps


router = APIRouter()

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@router.get("/events", summary="SSE 流式识别事件")
async def events():
    """
    无会话时保持连接，发 waiting 心跳；
    会话启动后自动订阅并开始推送。
    """
    async def gen() -> AsyncGenerator[str, None]:
        # ---- 首帧握手 ----
        yield f"data: {json.dumps({'type': 'hello', 'msg': 'connected'}, ensure_ascii=False)}\n\n"

        current_session_id = None
        current_queue: queue.Queue | None = None
        loop = asyncio.get_event_loop()

        try:
            while True:
                session = deps.get_session()

                # ---- 无会话：发 waiting 心跳 ----
                if session is None or not session.running:
                    if current_queue is not None:
                        # 之前有会话，现在断了 → 取消订阅
                        try:
                            session_old = None  # 无法拿到，直接弃用旧 queue
                        except Exception:
                            pass
                        current_queue = None
                        current_session_id = None
                    yield f"data: {json.dumps({'type': 'waiting', 'message': '等待会话启动'}, ensure_ascii=False)}\n\n"
                    await asyncio.sleep(2.0)
                    continue

                # ---- 新会话：订阅 ----
                if session.session_id != current_session_id:
                    if current_queue is not None:
                        try:
                            session.unsubscribe(current_queue)
                        except Exception:
                            pass
                    current_queue = session.subscribe()
                    current_session_id = session.session_id
                    hello = {
                        "type": "hello",
                        "session_id": session.session_id,
                        "model": session.model,
                        "source": session.source,
                    }
                    yield f"data: {json.dumps(hello, ensure_ascii=False)}\n\n"

                # ---- 拉事件 ----
                try:
                    ev = await loop.run_in_executor(
                        None, lambda: current_queue.get(timeout=1.0)
                    )
                except queue.Empty:
                    yield ": ping\n\n"
                except RuntimeError:
                    # 2026-12-04：进程退出时线程池已关闭
                    # （cannot schedule new futures after shutdown），安静收尾
                    break
                else:
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

        except asyncio.CancelledError:
            pass
        finally:
            if current_queue is not None:
                session = deps.get_session()
                if session is not None:
                    try:
                        session.unsubscribe(current_queue)
                    except Exception:
                        pass

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers=_SSE_HEADERS,
    )