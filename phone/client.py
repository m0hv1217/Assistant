#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""MU 手机节点客户端（只用标准库 urllib，不引第三方依赖）。

协议见 .dsh-dev/refs/MU-ref/docs/协议-目MU给assistant.md：
    GET /api/v1/hello
    GET  /api/v1/ai?token=
    GET  /api/v1/ai/recent?token=&since=N
    GET  /api/v1/live.jpg?token=
    POST /api/v1/pair
鉴权二选一：?token= 或 ?code=配对码（有 token 就优先 token；token 失效由网关重新配对）。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional


class MuError(Exception):
    """手机侧不可用/返回不对。文案已经是人话，可以直接给用户看。"""


class MuClient:
    def __init__(self, host: str, port: int = 8899, code: str = "",
                 token: str = "", timeout: float = 2.0):
        self.host = (host or "").strip()
        self.port = int(port or 8899)
        self.code = (code or "").strip()
        self.token = (token or "").strip()
        self.timeout = float(timeout)

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _url(self, path: str, **params) -> str:
        query = {k: v for k, v in params.items() if v not in (None, "")}
        if self.token:
            query["token"] = self.token
        elif self.code:
            query["code"] = self.code
        qs = urllib.parse.urlencode(query)
        return self.base + path + (("?" + qs) if qs else "")

    def _get(self, path: str, timeout: float | None = None, **params) -> bytes:
        url = self._url(path, **params)
        try:
            with urllib.request.urlopen(url, timeout=timeout or self.timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise MuError(f"手机返回 HTTP {status}")
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise MuError(f"手机返回 HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise MuError(f"连不上手机（{exc.reason}）") from exc
        except MuError:
            raise
        except Exception as exc:
            raise MuError(f"请求手机失败：{type(exc).__name__}: {exc}") from exc

    def _json(self, path: str, timeout: float | None = None, **params) -> dict:
        raw = self._get(path, timeout=timeout, **params)
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise MuError(f"手机返回的不是 JSON：{type(exc).__name__}") from exc
        if not isinstance(data, dict):
            raise MuError("手机返回的 JSON 不是对象")
        return data

    def hello(self, timeout: float | None = None) -> dict:
        return self._json("/api/v1/hello", timeout=timeout)

    def ai(self, timeout: float | None = None) -> dict:
        return self._json("/api/v1/ai", timeout=timeout)

    def recent(self, since: int = 0, timeout: float | None = None) -> dict:
        return self._json("/api/v1/ai/recent", timeout=timeout, since=int(since))

    def live_jpg(self, timeout: float | None = None) -> bytes:
        data = self._get("/api/v1/live.jpg", timeout=timeout)
        if not data or not data.startswith(b"\xff\xd8"):
            raise MuError("手机没返回 JPEG 画面（「实时查看」可能没开）")
        return data


    def pair(self, device_id: str, device_name: str,
             timeout: float | None = None) -> str:
        """POST /api/v1/pair，用配对码换 token 并返回。"""
        body = json.dumps({
            "code": self.code,
            "deviceId": device_id,
            "deviceName": device_name,
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + "/api/v1/pair", data=body, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                status = getattr(resp, "status", 200)
                raw = resp.read()
                if status != 200:
                    raise MuError(f"配对失败：HTTP {status}")
        except urllib.error.HTTPError as exc:
            raise MuError(f"配对失败：HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise MuError(f"配对失败：连不上手机（{exc.reason}）") from exc
        except MuError:
            raise
        except Exception as exc:
            raise MuError(f"配对失败：{type(exc).__name__}: {exc}") from exc
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise MuError(f"配对失败：手机返回的不是 JSON：{type(exc).__name__}") from exc
        token = str(data.get("token") or "").strip() if isinstance(data, dict) else ""
        if not token:
            raise MuError("配对失败：手机没有返回 token")
        return token


def scan_host(host: str, ports=None, timeout: float = 0.6) -> Optional[int]:
    """在 8899..8909 里找一个能回 /api/v1/hello 的端口。找不到返回 None。"""
    for port in (ports or range(8899, 8910)):
        client = MuClient(host, port, timeout=timeout)
        try:
            hello = client.hello()
            if isinstance(hello, dict):
                return int(port)
        except Exception:
            continue
    return None