#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""phone —— 把「目-MU」手机节点接进 Assistant 的小网关包。

对外只暴露三样东西：
    * 手机推送/拉取的识别结论（events.jsonl + 面板）
    * 一句中文背景（给 Controller 拼 prompt）
    * 手机实时画面（给视觉抓帧当额外来源）
"""
__all__ = ["config", "client", "discovery", "store", "ingest", "brief", "gateway", "whitelist"]