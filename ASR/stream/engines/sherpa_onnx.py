"""sherpa-onnx 引擎 provider（C3）：把现有 StreamEngine 的初始化接进 provider 接口。

现有 engine.py 里按模型类型写的 _init_* 方法（transducer / paraformer /
sense_voice / paraformer_offline / generic_offline）原样保留，这里只做
「类型 → 初始化方法」的分派；以后加新引擎时新增一个 provider 文件并
register() 即可，不需要改 engine.py 的这段分派逻辑。
"""
from __future__ import annotations

from typing import Any

from .base import AsrProvider, register

_STREAMING_TYPES = {"transducer", "paraformer"}

_INIT_METHOD = {
    "transducer": "_init_transducer",
    "paraformer": "_init_paraformer",
    "sense_voice": "_init_sense_voice",
    "paraformer_offline": "_init_paraformer_offline",
    "generic_offline": "_init_generic_offline",
}


class SherpaOnnxProvider(AsrProvider):
    name = "sherpa_onnx"
    types = set(_INIT_METHOD)
    streaming = False  # 见 is_streaming：按模型类型判断
    silence_flush_types = {"generic_offline"}

    def is_streaming(self, model_type: str) -> bool:
        return str(model_type or "") in _STREAMING_TYPES

    def init_recognizer(self, engine: Any) -> None:
        mc = engine._mc
        fn = _INIT_METHOD.get(getattr(mc, "type", ""))
        if fn is None:
            raise ValueError(f"未知模型类型: {mc.type}（来自 {mc.name}）")
        getattr(engine, fn)()


sherpa_onnx_provider = register(SherpaOnnxProvider())

__all__ = ["SherpaOnnxProvider", "sherpa_onnx_provider"]
