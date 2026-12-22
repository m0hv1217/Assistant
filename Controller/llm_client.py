#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
LLMClient —— llama-server 的 OpenAI 兼容客户端

环境隔离：
    - Controller 运行在 snn_env
    - llama-server 运行在主机 Python（.exe）
    - 两者通过 HTTP :8080 交互，**不共享任何 Python 包**
    - 本类只依赖 requests（已在 snn_env 里）

支持：
    - 纯文本 chat
    - 多模态 chat（图像 base64 走 image_url 字段）
    - probe() 单次探测 / 轮询等待（P2）
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import requests


def _ts() -> str:
    """与 Controller._ts() 相同格式的本地时间戳。"""
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _http_hint(code: int, body: str) -> str:
    """把 HTTP 状态码翻成一句能照着办的中文（不再只甩一行英文）。"""
    b = (body or "").strip().replace("\n", " ")[:160]
    if code in (401, 403):
        return f"密钥被拒绝（HTTP {code}）——去启动器换一个 Key。原文：{b}"
    if code == 402:
        return f"账户余额不足（HTTP 402）——去官网充值。原文：{b}"
    if code == 404:
        return f"地址或模型不存在（HTTP 404）——检查 api_base 是否以 /v1 结尾、模型名是否在列表里。原文：{b}"
    if code == 429:
        return f"请求太频繁或被限流（HTTP 429）——稍等再试。原文：{b}"
    if code == 503:
        return f"模型还在加载或服务过载（HTTP 503）。原文：{b}"
    if 400 <= code < 500:
        return f"请求被拒（HTTP {code}）——多半是模型名不对或参数不被支持。原文：{b}"
    return f"服务出错（HTTP {code}）。原文：{b}"


# ============================================================
# 配置
# ============================================================

@dataclass
class LLMConfig:
    """LLM 客户端配置"""
    base_url: str = "http://127.0.0.1:8080"
    model: str = ""              # 空 → 用服务端默认
    timeout: float = 60.0
    max_tokens: int = 256
    temperature: float = 0.7
    top_p: float = 0.9
    vision_mode: bool = False    # 是否发送图像
    # 正文被思考占满（剥完为空）时说的中性话；**不念思维链**
    empty_reply_fallback: str = "我在想，稍等一下。"
    api_key: str = ""            # 外部 API 密钥（本地 llama-server 留空）
    reasoning_effort: str = ""   # "none" = 让外部思考模型别思考（本地不用）
    external: bool = False       # True=外部后端（公网/局域网服务）


# ============================================================
# 客户端
# ============================================================

class LLMClient:
    """llama-server 客户端（OpenAI 兼容）"""

    def __init__(self, cfg: Optional[LLMConfig] = None):
        self.cfg = cfg or LLMConfig()
        self._session = requests.Session()
        if self.cfg.api_key:
            self._session.headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        self._available: Optional[bool] = None
        self._last_probe: float = 0.0
        self.last_auth_error: str = ""      # 外部后端返回 401/403 时记一笔
        self._cancel_wait = threading.Event()

        # 统计
        self.total_calls = 0
        self.total_success = 0
        self.last_reasoning: str = ""
        self.total_failures = 0
        self.total_ms = 0.0

    # ========================================================
    # 探测
    # ========================================================

    @property
    def _base(self) -> str:
        """归一化后的服务地址：去尾部斜杠与多余的 /v1（避免 /v1/v1/models）。"""
        b = (self.cfg.base_url or "").strip().rstrip("/")
        while b.endswith("/v1"):
            b = b[:-3].rstrip("/")
        return b

    def probe(self,
              force: bool = False,
              wait_timeout: float = 0.0,
              interval: float = 1.0) -> bool:
        """探测服务是否在线。

        wait_timeout <= 0：
            与现有行为保持一致，单次探测，5 秒内不重复探测（除非 force）。
        wait_timeout > 0：
            轮询等待，每次强制探测（绕开 5 秒缓存），直到就绪或超时。
            等待期间每轮打印已等 Ns，超时打印等待超时。
        """
        if wait_timeout <= 0:
            return self._probe_once(force=force)

        wait_timeout = float(wait_timeout)
        interval = max(0.05, float(interval or 1.0))
        start = time.time()

        while True:
            if self._cancel_wait.is_set():
                print(f"{_ts()} [LLMClient] LLM 就绪等待已取消")
                return False

            if self._probe_once(force=True):
                waited = time.time() - start
                if waited >= 0.5:
                    print(f"{_ts()} [LLMClient] LLM 服务已就绪（已等 {waited:.1f}s）")
                return True

            elapsed = time.time() - start
            if elapsed >= wait_timeout:
                print(f"{_ts()} [LLMClient] 等待超时（{elapsed:.1f}s，"
                      f"LLM 服务仍未就绪）")
                return False

            print(f"{_ts()} [LLMClient] 模型可能还在加载，已等 {elapsed:.0f}s"
                  f" / {wait_timeout:.0f}s ...")
            remaining = wait_timeout - elapsed
            time.sleep(min(interval, max(0.05, remaining)))

    def _probe_once(self, force: bool = False) -> bool:
        """单次探测：本地 llama-server 探 /health，外部 API 探 /v1/models。

        2026-12-04 修：原来不论本地还是外部，一律探 `{base}/health`。外部
        API（DeepSeek 等）根本没有这个路径，一律 404 → 被判"未就绪"，
        于是每一句都要先空等 60 秒才放弃（日志里就是「模型可能还在加载，
        已等 Ns / 60s」连刷 60 行，然后「等待超时，放弃本次请求」）。
        实测同一个 Key 直接请求 API 只要 0.65 秒就回话。
        """
        now = time.time()
        if (not force
                and self._available is not None
                and now - self._last_probe < 5.0):
            return self._available

        self._last_probe = now

        if self.cfg.external:
            # 外部 API：能应答就算就绪；401/403 也算（密钥问题让 chat 去报）
            self._available = self.is_reachable(timeout=5.0)
            return self._available

        try:
            r = self._session.get(f"{self._base}/health", timeout=2)
            self._available = (r.status_code == 200)
        except Exception:
            self._available = False
        return self._available

    def masked_key(self) -> str:
        """给日志/页面用的打码密钥：sk-…abcd，从不输出明文。"""
        k = (self.cfg.api_key or "").strip()
        if not k:
            return "(未设置)"
        if len(k) <= 8:
            return "***"
        return f"{k[:3]}…{k[-4:]}"

    def backend_label(self) -> str:
        if self.cfg.external:
            return f"外部 API {self._base}（密钥 {self.masked_key()}）"
        return f"本地 {self._base}"

    def is_reachable(self, timeout: float = 1.5) -> bool:
        """是否有人应答。

        本地 llama-server 有 /health；外部 API（DeepSeek 等）没有，
        改探 /v1/models —— 401/403 说明"能连上但密钥不对"，也返回 True，
        由调用方读 self.last_auth_error 决定怎么提示。
        """
        self.last_auth_error = ""
        if not self.cfg.external:
            try:
                self._session.get(f"{self._base}/health", timeout=timeout)
                return True
            except Exception:
                return False
        try:
            r = self._session.get(f"{self._base}/v1/models", timeout=max(timeout, 5.0))
            if r.status_code in (401, 403):
                self.last_auth_error = f"密钥被拒绝（HTTP {r.status_code}）"
                return True
            return True
        except Exception:
            return False

    def wait_ready(self, timeout: float, interval: float = 1.0) -> bool:
        """轮询等待 LLM 服务就绪（最多 timeout 秒）。"""
        return self.probe(force=True, wait_timeout=timeout, interval=interval)

    def cancel_wait(self):
        """请求当前/后续的就绪轮询尽快退出（用于进程停止）。"""
        self._cancel_wait.set()

    # ========================================================
    # 能力探测（判断模型是不是多模态）
    # ========================================================

    def detect_capabilities(self, timeout: float = 5.0) -> dict:
        """问 llama-server「这个模型能吃什么」。

        依据 /v1/models 的
            data[0].architecture.input_modalities = ["text"] / ["text","vision"]
        （llama.cpp 会按是否加载了 mmproj 报 vision）。

        返回 {"ok","model","input_modalities","vision","error"}
        """
        out = {"ok": False, "model": "", "input_modalities": [],
               "vision": False, "error": None}
        try:
            r = self._session.get(f"{self._base}/v1/models",
                                  timeout=timeout)
            if r.status_code != 200:
                out["error"] = f"HTTP {r.status_code}"
                return out
            items = (r.json() or {}).get("data") or []
            if not items:
                out["error"] = "模型列表为空"
                return out
            first = items[0]
            out["model"] = str(first.get("id") or "")
            mods = ((first.get("architecture") or {}).get("input_modalities")
                    or [])
            out["input_modalities"] = [str(m) for m in mods]
            out["vision"] = any(
                str(m).lower() in ("vision", "image", "images") for m in mods)
            out["ok"] = True
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        return out

    # ========================================================
    # 主接口
    # ========================================================

    def chat(self,
             messages: list[dict],
             images: Optional[list[str]] = None,
             _retried: bool = False,
             **overrides) -> Optional[str]:
        """发送 chat 请求。

        参数：
            messages:  OpenAI 格式的消息列表
            images:    base64 编码的 JPEG 列表（不含 data: 前缀）
                       仅 cfg.vision_mode=True 时使用
            overrides: 覆盖 max_tokens / temperature / top_p

        返回：
            助手回应的文本（str），或 None（失败）
        """
        self.total_calls += 1
        self.last_reasoning = ""      # 每次请求重置；成功时填本轮思维链

        payload = {
            "model": self.cfg.model or "default",
            "messages": self._prepare_messages(messages, images),
            "max_tokens": overrides.get("max_tokens", self.cfg.max_tokens),
            "temperature": overrides.get("temperature", self.cfg.temperature),
            "top_p": overrides.get("top_p", self.cfg.top_p),
            "stream": False,
            **({"reasoning_effort": self.cfg.reasoning_effort}
               if self.cfg.reasoning_effort else {}),
        }

        try:
            t0 = time.time()
            r = self._session.post(
                f"{self._base}/v1/chat/completions",
                json=payload,
                timeout=self.cfg.timeout,
            )
            elapsed_ms = (time.time() - t0) * 1000
            self.total_ms += elapsed_ms

            if r.status_code != 200:
                self.total_failures += 1
                print(f"{_ts()} [LLMClient] {_http_hint(r.status_code, r.text)}")
                return None

            data = r.json()
            try:
                self.last_reasoning = LLMClient._reasoning_text(data) or ""
            except Exception:
                self.last_reasoning = ""
            # 正文里如果混了 <think>…</think>，剥出来并入 last_reasoning
            try:
                msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
                clean0, inline_think = LLMClient.split_think(
                    LLMClient._content_text(msg.get("content", "")) or "")
                if inline_think:
                    self.last_reasoning = (self.last_reasoning + "\n" + inline_think).strip()
            except Exception:
                pass
            text = self._extract_text(data)
            if text is None:
                # 带思考的模型可能把预算全花在 reasoning_content 上（finish=length）
                finish = LLMClient._finish_reason(data)
                reasoning = LLMClient._reasoning_text(data)
                if (not _retried and finish == "length" and reasoning):
                    bigger = min(4096, max(256, int(payload["max_tokens"])) * 2)
                    print(f"{_ts()} [LLMClient] 正文被思考吃光（finish=length），"
                          f"用 max_tokens={bigger} 重试一次")
                    return self.chat(messages, images=images, _retried=True,
                                     **{**overrides, "max_tokens": bigger})
                if reasoning and finish != "length":
                    # 思考有内容、正文被吃光：给一句中性话，思维链留在 last_reasoning 给页面看
                    self.total_success += 1
                    print(f"{_ts()} [LLMClient] 正文被思考占满，改用中性回复"
                          f"（思考 {len(reasoning)} 字已保留给页面）")
                    return str(getattr(self.cfg, "empty_reply_fallback",
                                       "我在想，稍等一下。"))
                self.total_failures += 1
                print(f"[LLMClient] 无法解析响应（finish={finish}, "
                      f"reasoning={len(reasoning or '')} 字）: {str(data)[:160]}")
                return None

            self.total_success += 1
            return text

        except requests.Timeout:
            self.total_failures += 1
            print(f"[LLMClient] 请求超时（{self.cfg.timeout}s）")
            return None
        except requests.ConnectionError as e:
            self.total_failures += 1
            self._available = False
            print(f"[LLMClient] 无法连接 {self.cfg.base_url}")
            return None
        except Exception as e:
            self.total_failures += 1
            print(f"[LLMClient] 请求失败: {type(e).__name__}: {e}")
            return None

    # ========================================================
    # 内部
    # ========================================================

    def _prepare_messages(self, messages: list[dict],
                          images: Optional[list[str]]) -> list[dict]:
        """如果 images 非空且 vision_mode，把最后一条 user 消息改成多模态格式。

        llama-server 的 mtmd 接口接受 OpenAI 的 image_url 格式，
        base64 走 data:image/jpeg;base64,... 前缀。
        """
        if not images or not self.cfg.vision_mode:
            return messages

        out = []
        for i, m in enumerate(messages):
            is_last_user = (
                i == len(messages) - 1 and m.get("role") == "user"
            )
            if not is_last_user:
                out.append(m)
                continue

            content = [
                {"type": "text", "text": m.get("content", "")},
            ]
            for b64 in images:
                content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                })
            out.append({"role": "user", "content": content})

        return out

    def chat_stream(self,
                    messages: list[dict],
                    images: Optional[list[str]] = None,
                    on_delta=None,
                   **overrides) -> Optional[str]:
        """流式 chat：边收边回调 on_delta(当前正文, 当前思考文本)。

        与 chat() 的区别只有传输方式——正文/思考的清洗规则完全一致：
        收完后仍用 split_think() 剥 `<think>`，剥出的并入 last_reasoning。
        返回最终可念正文（None 表示失败）。
        """
        import json as _json

        self.total_calls += 1
        self.last_reasoning = ""

        payload = {
            "model": self.cfg.model or "default",
            "messages": self._prepare_messages(messages, images),
            "max_tokens": overrides.get("max_tokens", self.cfg.max_tokens),
            "temperature": overrides.get("temperature", self.cfg.temperature),
            "top_p": overrides.get("top_p", self.cfg.top_p),
            "stream": True,
            **({"reasoning_effort": self.cfg.reasoning_effort}
               if self.cfg.reasoning_effort else {}),
        }

        raw_content = ""
        raw_reason = ""
        try:
            t0 = time.time()
            with self._session.post(
                f"{self._base}/v1/chat/completions",
                json=payload, timeout=self.cfg.timeout, stream=True,
            ) as r:
                if r.status_code != 200:
                    self.total_failures += 1
                    print(f"[LLMClient] 流式 HTTP {r.status_code}: {r.text[:160]}")
                    return None
                for line in r.iter_lines(decode_unicode=False):
                    if not line:
                        continue
                    s = line.decode("utf-8", errors="replace").strip()
                    if s.startswith("data:"):
                        s = s[5:].strip()
                    if not s or s == "[DONE]":
                        if s == "[DONE]":
                            break
                        continue
                    try:
                        obj = _json.loads(s)
                    except Exception:
                        continue
                    ch = (obj.get("choices") or [{}])[0]
                    d = ch.get("delta") or {}
                    rc = d.get("reasoning_content") or ""
                    c = d.get("content") or ""
                    if rc:
                        raw_reason += rc
                    if c:
                        raw_content += c
                    if on_delta is not None and (rc or c):
                        try:
                            clean_now, _inline = LLMClient.split_think(raw_content)
                            think_now = (raw_reason + ("\n" + _inline if _inline else "")).strip()
                            on_delta(clean_now, think_now)
                        except Exception:
                            pass
            self.total_ms += (time.time() - t0) * 1000

            clean, inline_think = LLMClient.split_think(raw_content)
            think = (raw_reason + ("\n" + inline_think if inline_think else "")).strip()
            self.last_reasoning = think
            if clean.strip():
                self.total_success += 1
                return clean.strip()
            if think:
                self.total_success += 1
                print(f"{_ts()} [LLMClient] 流式：正文被思考占满，改用中性回复")
                return str(getattr(self.cfg, "empty_reply_fallback", "我在想，稍等一下。"))
            self.total_failures += 1
            print(f"[LLMClient] 流式响应为空（思考 {len(think)} 字）")
            return None
        except requests.Timeout:
            self.total_failures += 1
            print(f"[LLMClient] 流式请求超时（{self.cfg.timeout}s）")
            return None
        except requests.ConnectionError:
            self.total_failures += 1
            self._available = False
            print(f"[LLMClient] 流式无法连接 {self.cfg.base_url}")
            return None
        except Exception as e:
            self.total_failures += 1
            print(f"[LLMClient] 流式请求失败: {type(e).__name__}: {e}")
            return None

    @staticmethod
    def _extract_text(data: dict) -> Optional[str]:
        """从 OpenAI 兼容响应里取文本。

        注意：有些模型（带思考的）会把内容放进 reasoning_content，
        正文 content 为空且 finish_reason=length（token 被思考吃光）。
        这种情况下退回用 reasoning_content，别让整句直接变成"无响应"。
        """
        try:
            choices = data.get("choices", [])
            if not choices:
                return None
            msg = choices[0].get("message", {}) or {}
            text = LLMClient._content_text(msg.get("content", ""))
            if text:
                return text

            # 注意：这里**不再**回退到 reasoning_content。
            # 半截思考不是回答；上层会看 finish_reason 决定是否加倍重试。
            return None
        except Exception:
            return None

    @staticmethod
    def _finish_reason(data: dict) -> str:
        try:
            return str(data.get("choices", [{}])[0].get("finish_reason") or "")
        except Exception:
            return ""

    @staticmethod
    def _reasoning_text(data: dict) -> str:
        try:
            msg = data.get("choices", [{}])[0].get("message", {}) or {}
            r = msg.get("reasoning_content")
            return r.strip() if isinstance(r, str) else ""
        except Exception:
            return ""

    @staticmethod
    def split_think(text: str) -> tuple[str, str]:
        """把正文里混入的思考剥出来，返回 (可念的正文, 思考文本)。

        支持的写法（实测 MiniCPM-V-4.7 会吐 `</think>`）：
          1. `<think>思考</think>正文` / `<THINK>` / 多个成对标签
          2. 只有 `</think>` 半截：之前算思考，之后算正文
          3. 只有 `<think>` 开头没闭合：整段当思考（正文为空）
        """
        import re

        if not text:
            return "", ""
        raw = text
        think_parts: list[str] = []

        # 1) 成对标签
        def _grab(m):
            think_parts.append(m.group(1))
            return ""

        cleaned = re.sub(r"<think\b[^>]*>(.*?)</think\s*>", _grab, raw,
                         flags=re.S | re.I)

        # 2) 只剩 </think>：前一半是思考
        if re.search(r"</think\s*>", cleaned, flags=re.I):
            idx = re.search(r"</think\s*>", cleaned, flags=re.I).end()
            head, tail = cleaned[:idx], cleaned[idx:]
            think_parts.append(re.sub(r"</think\s*>", "", head, flags=re.I))
            cleaned = tail

        # 3) 只有 <think 没闭合
        m = re.search(r"<think\b[^>]*>", cleaned, flags=re.I)
        if m:
            think_parts.append(cleaned[m.end():])
            cleaned = cleaned[: m.start()]

        clean = cleaned.strip()
        think = "\n".join(p.strip() for p in think_parts if p and p.strip()).strip()
        return clean, think

    @staticmethod
    def _content_text(content) -> Optional[str]:
        if isinstance(content, str):
            clean, _think = LLMClient.split_think(content)
            return clean.strip() or None
        if isinstance(content, list):
            # 某些多模态响应是 list of {"type": "text", "text": ...}
            parts = []
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text":
                    parts.append(p.get("text", ""))
            return "".join(parts).strip() or None
        return None

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        avg_ms = (self.total_ms / self.total_calls
                  if self.total_calls else 0.0)
        return {
            "available": self._available,
            "base_url": self.cfg.base_url,
            "vision_mode": self.cfg.vision_mode,
            "total_calls": self.total_calls,
            "total_success": self.total_success,
            "total_failures": self.total_failures,
            "avg_ms": round(avg_ms, 1),
        }