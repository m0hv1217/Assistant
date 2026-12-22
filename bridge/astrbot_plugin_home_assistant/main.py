# -*- coding: utf-8 -*-
"""AstrBot 插件：在 QQ 里和家里的助手对话（走 Assistant 的桥接服务）。

命令：
    /家 <一句话>     问家里的助手（例如 /家 今天家里有人吗）
    /家状态          看桥和助手在不在线
别名：/ha、/助手

安装：把整个 astrbot_plugin_home_assistant 目录拷进
    C:\\Users\\<你>\\.astrbot\\data\\plugins\\
然后在 AstrBot WebUI 重载插件。

与 DSH 的关系：DSH 用的是 /dsh 命令（dsh-astrbot-ingress :3188），
本插件用 /家 前缀，两者互不干扰，可以同时装。
"""
import time

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

DEFAULTS = {
    "bridge_url": "http://127.0.0.1:8097",
    "token": "",
    "timeout": 120,
    "prefixes": "家,ha,助手",
}


@register("astrbot_plugin_home_assistant", "Assistant", "在 QQ 里和本地家庭助手对话", "1.0.0")
class HomeAssistantPlugin(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        self.config = {**DEFAULTS, **(config or {})}
        self.base = str(self.config.get("bridge_url") or DEFAULTS["bridge_url"]).rstrip("/")
        self.token = str(self.config.get("token") or "").strip()
        self.timeout = float(self.config.get("timeout") or 120)

    # ---------- 内部 ----------
    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["X-Bridge-Token"] = self.token
        return h

    async def _health(self) -> dict:
        url = f"{self.base}/health"
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(url, timeout=aiohttp.ClientTimeout(total=8)) as r:
                    return await r.json(content_type=None)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def _ask(self, text: str) -> dict:
        url = f"{self.base}/chat"
        t0 = time.time()
        try:
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json={"text": text}, headers=self._headers(),
                                  timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
                    data = await r.json(content_type=None)
        except Exception as e:
            return {"ok": False, "error": f"连不上家里的桥（{type(e).__name__}）",
                    "elapsed": round(time.time() - t0, 2)}
        if not isinstance(data, dict):
            return {"ok": False, "error": "桥返回了看不懂的内容"}
        return data

    # ---------- 命令 ----------
    @filter.command("家")
    async def ask_home(self, event: AstrMessageEvent):
        """问家里的助手一句话。"""
        raw = (event.message_str or "").strip()
        # 去掉命令本身（/家、家、/ha …）
        text = raw
        for p in ("/", ""):
            for name in ("家", "ha", "助手"):
                tag = f"{p}{name}"
                if text.startswith(tag):
                    text = text[len(tag):].strip()
                    break
        if not text:
            yield event.plain_result(
                "用法：/家 今天家里有人吗\n（也可以 /家状态 看桥是否在线）")
            return

        logger.info(f"[家庭助手] 收到: {text[:40]}")
        res = await self._ask(text)
        if res.get("ok") and res.get("text"):
            used = res.get("elapsed")
            suffix = f"\n（{used}s）" if used else ""
            yield event.plain_result(f"{res['text']}{suffix}")
        else:
            yield event.plain_result(f"家里助手没答上来：{res.get('error') or '未知原因'}")

    @filter.command("家状态")
    async def home_status(self, event: AstrMessageEvent):
        """看桥和助手是否在线。"""
        h = await self._health()
        if not h.get("ok"):
            yield event.plain_result(f"桥连不上：{h.get('error') or '未知'}")
            return
        c = h.get("controller") or {}
        alive = "在线" if c.get("reachable") else "没启动"
        yield event.plain_result(
            f"桥：在线（{self.base}）\n助手控制器：{alive}\n地址：{c.get('url') or '-'}")

    async def terminate(self):
        logger.info("[家庭助手] 插件已卸载")
