"""ASR 引擎 provider 底座（C3 轻量适配层）。

一个 provider 负责一类模型类型的初始化与能力声明；引擎（engine.py）只按
模型类型向注册表要 provider，不再关心具体模型怎么加载。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


class AsrProvider:
    """ASR 引擎接口。子类需声明 name / types，并实现 init_recognizer。"""

    name: str = ""
    types: set = set()
    streaming: bool = False
    # 「说完一段再识别」的模型类型（不按固定窗口切句，交给静音检测）
    silence_flush_types: set = set()

    def init_recognizer(self, engine: Any) -> None:
        """为 engine 初始化 self.recognizer（由引擎在 __init__ 里调用）。"""
        raise NotImplementedError

    def is_streaming(self, model_type: str) -> bool:
        return bool(self.streaming)

    def capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "types": sorted(self.types),
            "streaming": bool(self.streaming),
            "offline": not bool(self.streaming),
        }


_REGISTRY: Dict[str, AsrProvider] = {}


def register(provider: AsrProvider) -> AsrProvider:
    """注册（或同名覆盖）一个 provider；切换引擎只需改注册表。"""
    if provider is None or not str(getattr(provider, "name", "") or "").strip():
        raise ValueError("引擎 provider 必须有名字")
    _REGISTRY[str(provider.name).strip()] = provider
    return provider


def get(name: str) -> AsrProvider:
    key = str(name or "").strip()
    p = _REGISTRY.get(key)
    if p is None:
        avail = ", ".join(sorted(_REGISTRY)) or "无"
        raise ValueError(f"未知的 ASR 引擎 provider：{name}（可用：{avail}）")
    return p


def list_providers() -> List[Dict[str, Any]]:
    return [p.capabilities() for p in _REGISTRY.values()]


def provider_for_type(model_type: str) -> Optional[AsrProvider]:
    """按模型类型找认领它的 provider；不认识返回 None。"""
    t = str(model_type or "").strip()
    for p in _REGISTRY.values():
        if t in p.types:
            return p
    return None
