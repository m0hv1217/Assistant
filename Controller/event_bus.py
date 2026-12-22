#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
EventBus —— 轻量事件总线

设计：
    - 发布/订阅模式，handler 在**调用线程**中执行
    - 每个 event_type 可以有多个 handler
    - handler 异常被捕获，不影响其他 handler
    - 线程安全（register/emit 用锁保护）
"""
from __future__ import annotations

import threading
from typing import Callable


class EventBus:
    """事件总线"""

    def __init__(self):
        self._handlers: dict[str, list[Callable]] = {}
        self._lock = threading.Lock()

    def on(self, event_type: str) -> Callable:
        """
        注册 handler 的装饰器。

        用法：
            @bus.on("cv_frame")
            def on_frame(event):
                ...
        """
        def deco(fn: Callable) -> Callable:
            with self._lock:
                self._handlers.setdefault(event_type, []).append(fn)
            return fn
        return deco

    def register(self, event_type: str, fn: Callable):
        """手动注册 handler（非装饰器版本）"""
        with self._lock:
            self._handlers.setdefault(event_type, []).append(fn)

    def emit(self, event_type: str, event: dict):
        """
        广播事件给所有 handler。
        handler 异常被捕获，只打印不中断。
        """
        with self._lock:
            handlers = list(self._handlers.get(event_type, []))

        for fn in handlers:
            try:
                fn(event)
            except Exception as e:
                print(f"[Bus] handler 异常 ({event_type}): "
                      f"{type(e).__name__}: {e}")

    def handler_count(self, event_type: str) -> int:
        with self._lock:
            return len(self._handlers.get(event_type, []))

    def list_event_types(self) -> list[str]:
        with self._lock:
            return sorted(self._handlers.keys())