"""ASR 引擎 provider 适配层（C3，轻量插件化）。

用法（以后加新引擎）：
    1. 在本目录新增一个 provider 文件，继承 AsrProvider，声明 name / types，
       实现 init_recognizer(engine)；
    2. 在文件末尾 register(MyProvider())；
    3. 在本文件里 import 一下（导入即注册）。
engine.py 只按模型类型向注册表要 provider，不用改。
"""
from .base import AsrProvider, register, get, list_providers, provider_for_type
from . import sherpa_onnx  # noqa: F401  （导入即注册默认 provider）

__all__ = [
    "AsrProvider",
    "register",
    "get",
    "list_providers",
    "provider_for_type",
]
