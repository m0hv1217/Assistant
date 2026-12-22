#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SSESubscriber —— 通用 SSE 订阅器（含自动重连）

设计：
    - 每个订阅器是一个守护线程
    - 连接 → 逐行读取 → 解析 → 路由 → 回调
    - 断线自动重连（固定 3 秒延迟）
    - 用 requests.iter_lines() 读 SSE，不引入额外依赖
"""
from __future__ import annotations

import json
import threading
import time
from typing import Callable, Optional

import requests


# 路由函数签名：event dict → event_type (str) 或 None（忽略）
EventRouter = Callable[[dict], Optional[str]]


class SSESubscriber(threading.Thread):
    """SSE 订阅线程"""

    def __init__(self,
                 name: str,
                 url: str,
                 router: EventRouter,
                 on_event: Callable[[str, dict], None],
                 reconnect_delay: float = 3.0,
                 verbose: bool = True):
        """
        参数：
            name:             订阅器名字（日志用）
            url:              SSE 端点 URL
            router:           路由函数，把 event dict 转成 event_type
            on_event:         处理回调，签名为 (event_type, event)
            reconnect_delay:  断线重连延迟（秒）
            verbose:          是否打印连接/断开日志
        """
        super().__init__(daemon=True, name=f"SSE-{name}")
        self.sub_name = name
        self.url = url
        self.router = router
        self.on_event = on_event
        self.reconnect_delay = reconnect_delay
        self.verbose = verbose

        self._stop_evt = threading.Event()
        self._connected = False
        self._event_count = 0
        self._reconnect_count = 0

    # ========================================================
    # 生命周期
    # ========================================================

    def run(self):
        while not self._stop_evt.is_set():
            try:
                self._read_stream()
            except Exception as e:
                if not self._stop_evt.is_set() and self.verbose:
                    print(f"[{self.sub_name}] 连接异常: "
                          f"{type(e).__name__}: {e}")

            self._connected = False

            if self._stop_evt.is_set():
                break
            self._reconnect_count += 1
            time.sleep(self.reconnect_delay)

    def stop(self):
        self._stop_evt.set()

    # ========================================================
    # 核心读取
    # ========================================================

    def _read_stream(self):
        if self.verbose:
            print(f"[{self.sub_name}] 连接 {self.url}")

        # timeout=(连接超时, 读超时)；读超时 None 表示无限等待
        with requests.get(self.url, stream=True,
                          timeout=(5, None),
                          headers={"Accept": "text/event-stream"}) as r:
            if r.status_code != 200:
                if self.verbose:
                    print(f"[{self.sub_name}] HTTP {r.status_code}")
                return

            self._connected = True
            if self.verbose:
                print(f"[{self.sub_name}] 已连接")

            for line in r.iter_lines(decode_unicode=True):
                if self._stop_evt.is_set():
                    break
                if not line or not line.startswith("data:"):
                    # 忽略注释行（: ping）和空行
                    continue

                payload = line[5:].strip()
                if not payload:
                    continue

                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue

                # 路由
                try:
                    event_type = self.router(event)
                except Exception as e:
                    print(f"[{self.sub_name}] router 异常: {e}")
                    continue

                if event_type is None:
                    continue

                self._event_count += 1
                try:
                    self.on_event(event_type, event)
                except Exception as e:
                    print(f"[{self.sub_name}] handler 异常: "
                          f"{type(e).__name__}: {e}")

    # ========================================================
    # 状态
    # ========================================================

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def event_count(self) -> int:
        return self._event_count

    @property
    def reconnect_count(self) -> int:
        return self._reconnect_count