#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
VisionCapture —— 从 CV 服务或手机网关抓取原始快照，base64 编码供视觉 LLM 使用

设计：
    - 默认走 Controller 自带的代理端点 /api/cv/snapshot/raw
      （避免直连 CV 服务，跟随 Controller 的 cv_events_url 配置）
    - 手机接入（USB）的 attach_url 先试，其次 extra_urls（例如手机网关的
      /snapshot.jpg），都失败再回退原来的本机 CV 代理
      （优先级：USB 外接 > 手机网关 > 本机 CV）
    - 短时缓存：同一秒内不重复抓
    - 手机源连续失败 2 次后 5 秒内不再试（负缓存），
      同一原因的失败日志 30 秒只打一次，避免刷屏
"""
from __future__ import annotations

import base64
import time
from typing import Optional

import requests


def _shrink_jpeg(data: bytes, max_side: int = 512, quality: int = 80) -> bytes:
    """把截图缩到长边 max_side 再发（2026-10-22 提速）。

    原图 1280x720 约 200KB，缩到 640 长边约 40KB；视觉 token 数与像素相关，
    缩放后 prompt eval 明显变快，显存也省一点。失败就原样返回。
    """
    try:
        from PIL import Image
        import io as _io

        im = Image.open(_io.BytesIO(data))
        if max(im.size) <= max_side:
            return data
        im.thumbnail((max_side, max_side))
        buf = _io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=quality, optimize=True)
        return buf.getvalue()
    except Exception:
        return data


class VisionCapture:
    """抓取 CV 服务或手机网关的最新原始帧，base64 编码"""

    def __init__(self,
                 proxy_base: str = "http://127.0.0.1:8095",
                 cache_sec: float = 0.5,
                 timeout: float = 3.0,
                 extra_urls: list[str] | None = None,
                 extra_cache_sec: float = 1.0,
                 attach_url: Optional[str] = None):
        self.proxy_base = proxy_base.rstrip("/")
        self.cache_sec = cache_sec
        self.timeout = timeout
        self.extra_urls = [str(u).strip() for u in (extra_urls or []) if str(u).strip()]
        # USB 手机接入（独立参数，绝不进 extra_urls —— phone/selftest 断言依赖）
        self.attach_url = str(attach_url).strip() if attach_url else ""
        self.extra_cache_sec = max(0.2, float(extra_cache_sec))
        self._session = requests.Session()
        self._cache_ttl = float(cache_sec)
        self._last_ts: float = 0.0
        self._last_b64: Optional[str] = None

        # 负缓存：extra_url -> 连续失败次数 / 屏蔽到什么时候
        self._extra_fail: dict[str, int] = {}
        self._extra_block_until: dict[str, float] = {}
        # 同因日志限流：key -> 上次打印时间
        self._log_ts: dict[str, float] = {}
        self._last_logged_source = ""
        self.last_source: Optional[str] = None

        # 统计
        self.total_grabs = 0
        self.total_failures = 0

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _log_once(self, key: str, message: str, gap: float = 30.0) -> None:
        now = time.time()
        if now - self._log_ts.get(key, 0.0) >= gap:
            self._log_ts[key] = now
            print(message)

    def _note_success(self, source: str, content: bytes, ttl: float) -> str:
        self._last_b64 = base64.b64encode(_shrink_jpeg(content)).decode("ascii")
        self._last_ts = time.time()
        self._cache_ttl = max(0.05, float(ttl))
        self.last_source = source
        if source != "proxy":
            self._extra_fail[source] = 0
            if self._last_logged_source != source:
                print(f"[VisionCapture] 用了手机源：{source}")
                self._last_logged_source = source
        else:
            if (self.attach_url or self.extra_urls) and self._last_logged_source != "proxy":
                print("[VisionCapture] 手机画面不可用，回退本机摄像头源")
                self._last_logged_source = "proxy"
        return self._last_b64

    def _note_failure(self, source: str, exc: Exception, phone: bool) -> None:
        self.total_failures += 1
        if phone:
            count = self._extra_fail.get(source, 0) + 1
            self._extra_fail[source] = count
            if count >= 2:
                self._extra_block_until[source] = time.time() + 5.0
                self._log_once(
                    "block:" + source,
                    f"[VisionCapture] 手机源连续失败 {count} 次（{type(exc).__name__}），"
                    f"5 秒内先不试：{source}",
                    gap=30.0,
                )
            else:
                self._log_once(
                    "fail:" + source,
                    f"[VisionCapture] 抓帧失败（手机源）：{type(exc).__name__}: {exc}；"
                    f"先试下一个来源",
                    gap=30.0,
                )
        else:
            self._log_once(
                "fail:proxy",
                f"[VisionCapture] 抓帧失败: {type(exc).__name__}: {exc}",
                gap=30.0,
            )

    # ------------------------------------------------------------------
    # 主接口
    # ------------------------------------------------------------------
    def grab_b64(self) -> Optional[str]:
        """抓最新一帧，返回 base64 字符串（不含 data: 前缀）。

        返回 None 表示所有来源都失败（CV 服务未启动 / 手机不在线 / 摄像头未就绪）。
        """
        now = time.time()
        if (self._last_b64 is not None
                and now - self._last_ts < self._cache_ttl):
            return self._last_b64

        self.total_grabs += 1

        # 1) 先试手机来源：USB 外接（attach_url）→ 手机网关（extra_urls）
        phone_urls = ([self.attach_url] if self.attach_url else []) + list(self.extra_urls)
        for url in phone_urls:
            blocked = self._extra_block_until.get(url, 0.0)
            if blocked > now:
                continue
            try:
                r = self._session.get(url, timeout=self.timeout)
                if r.status_code != 200 or not r.content:
                    raise RuntimeError(f"HTTP {r.status_code} / 空响应")
                return self._note_success(url, r.content, self.extra_cache_sec)
            except Exception as exc:
                self._note_failure(url, exc, phone=True)
                continue

        # 2) 回退原来的本机 CV 代理
        try:
            r = self._session.get(
                f"{self.proxy_base}/api/cv/snapshot/raw",
                timeout=self.timeout,
            )
            if r.status_code != 200 or not r.content:
                raise RuntimeError(f"HTTP {r.status_code} / 空响应")
            return self._note_success("proxy", r.content, self.cache_sec)
        except Exception as exc:
            self._note_failure("proxy", exc, phone=False)
            return None

    def stats(self) -> dict:
        now = time.time()
        return {
            "proxy_base": self.proxy_base,
            "attach_url": self.attach_url,
            "extra_urls": list(self.extra_urls),
            "last_source": self.last_source,
            "total_grabs": self.total_grabs,
            "total_failures": self.total_failures,
            "cache_age_sec": round(now - self._last_ts, 2)
                             if self._last_ts else None,
            "blocked_extras": [
                url for url, until in self._extra_block_until.items()
                if until > now
            ],
        }
