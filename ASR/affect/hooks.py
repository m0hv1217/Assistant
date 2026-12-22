#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
hooks.py —— Stream ASR 音频 hook 适配器（支持语言选择）

把 AsyncAudioAffectWorker 包装成一个"音频 hook"，注册到 StreamSession。
StreamSession 每收到一块音频，就会调用这个 hook，把音频推给 SER worker。

设计原则：
    1. hook 运行在 Stream ASR 的采集消费线程里，必须极快（微秒级）
    2. hook 只做 submit（put_nowait），绝不做重活
    3. 所有累积 / 推理都在 worker 的工作线程里

线程模型：
    [Stream ASR 采集消费线程]
        │ _on_audio(audio)
        ├─ engine.feed(audio) → ASR 事件
        └─ hook(audio) → worker.submit(audio)   ← 极快，只 put_nowait
                              │
                              ▼
                        [AsyncAudioAffect 工作线程]
                            → 累积 → 推理 → AudioStateVector

用法：
    from affect.async_worker import AsyncAudioAffectWorker
    from affect.extractor import AudioAffectExtractor
    from affect.hooks import make_ser_hook

    worker = AsyncAudioAffectWorker(
        extractor_factory=lambda: AudioAffectExtractor(
            model_dir="models/sensevoice",
            sample_rate=16000,
            language="zh",
        ),
        interval_sec=2.0,
    )
    worker.start()

    hook = make_ser_hook(worker)
    session.add_hook(hook)         # 注册到 StreamSession
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Optional

import numpy as np

if TYPE_CHECKING:
    # 仅用于类型标注，避免运行时循环导入
    from .async_worker import AsyncAudioAffectWorker


# ============================================================
# Hook 工厂
# ============================================================

def make_ser_hook(worker: "AsyncAudioAffectWorker") -> Callable[[np.ndarray], None]:
    """
    创建一个 SER hook。

    参数：
        worker: AsyncAudioAffectWorker 实例

    返回：
        hook(audio_int16) → None
        —— 只做 submit，不做任何重活（保证不阻塞采集线程）
    """
    def hook(audio_int16: np.ndarray) -> None:
        try:
            worker.submit(audio_int16)
        except Exception as e:
            # hook 绝不能抛异常——否则会打断 Stream ASR 的采集循环
            print(f"[SerHook] submit 异常: {type(e).__name__}: {e}")

    # 给 hook 起个名字，方便调试
    hook.__name__ = "ser_hook"
    hook.__doc__ = "把音频块推给 AsyncAudioAffectWorker"

    return hook


# ============================================================
# 可选：端点触发 hook
# ============================================================

def make_endpoint_hook(worker: "AsyncAudioAffectWorker") -> Callable[[], None]:
    """
    创建一个"端点触发" hook。

    用途：当 Stream ASR 检测到端点（静音切句）时，让 SER worker 强制
          对当前缓冲区做一次推理——确保最后一段不足最小窗口的音频
          也被识别。

    注：这个 hook 是**可选**的。当前 AsyncAudioAffectWorker 的 submit
        接口只接受音频，没有 force 接口。如果将来要给 worker 加
        force_submit()，可以配合使用。

    返回：
        hook() → None
    """
    def hook() -> None:
        try:
            force = getattr(worker, "force_submit", None)
            if callable(force):
                force()
        except Exception as e:
            print(f"[SerHook] force 异常: {type(e).__name__}: {e}")

    hook.__name__ = "ser_endpoint_hook"
    hook.__doc__ = "端点触发：让 SER worker 强制推理当前缓冲"
    return hook


# ============================================================
# 便捷：一次性创建 worker + hook
# ============================================================

def build_ser_pipeline(model_dir: str,
                       sample_rate: int = 16000,
                       min_duration_sec: float = 1.5,
                       max_duration_sec: float = 5.0,
                       interval_sec: float = 2.0,
                       num_threads: int = 2,
                       language: str = "auto",
                       enabled: bool = True):
    """
    一站式构建 SER 链路：创建 extractor、worker，启动 worker，返回 (worker, hook)。

    典型用法（在 StreamSession.start_session 里）：
        worker, hook = build_ser_pipeline(
            model_dir=cfg.ser.model_dir,
            sample_rate=cfg.sample_rate,
            min_duration_sec=cfg.ser.min_duration_sec,
            max_duration_sec=cfg.ser.max_duration_sec,
            interval_sec=cfg.ser.interval_sec,
            language=cfg.ser.resolve_language(),
        )
        session.add_hook(hook)
        session.ser_worker = worker

    参数：
        language: 识别语言：auto | zh | en | yue | ja | ko
                  非法值会被 AudioAffectExtractor 内部回退到 "auto"

    返回：
        (worker, hook) —— worker 已 start()，hook 已就绪可注册
        失败时返回 (None, None)
    """
    if not enabled:
        return None, None

    try:
        from .extractor import AudioAffectExtractor
        from .async_worker import AsyncAudioAffectWorker

        worker = AsyncAudioAffectWorker(
            extractor_factory=lambda: AudioAffectExtractor(
                model_dir=model_dir,
                sample_rate=sample_rate,
                min_duration_sec=min_duration_sec,
                max_duration_sec=max_duration_sec,
                num_threads=num_threads,
                language=language,
            ),
            interval_sec=interval_sec,
        )
        worker.start()
        hook = make_ser_hook(worker)
        return worker, hook

    except Exception as e:
        print(f"[SerPipeline] 构建失败: {type(e).__name__}: {e}")
        return None, None


# ============================================================
# 自测
# ============================================================

if __name__ == "__main__":
    """
    简易自测：创建 mock worker，验证 hook 能正常 submit。
    """
    import time

    class MockWorker:
        def __init__(self):
            self.received = []
        def submit(self, audio):
            self.received.append(len(audio))

    print("=" * 78)
    print(" hooks.py 自测")
    print("=" * 78)

    # ---- 测试 1: 基本 hook ----
    print("\n[1] make_ser_hook 基本功能")
    mock = MockWorker()
    hook = make_ser_hook(mock)
    print(f"  hook 名字: {hook.__name__}")
    print(f"  hook 文档: {hook.__doc__}")

    # 送入几块假音频
    for i in range(3):
        audio = np.zeros(1600, dtype=np.int16)
        hook(audio)
    print(f"  mock 收到 {len(mock.received)} 块，"
          f"每块样本数: {mock.received}")

    # ---- 测试 2: hook 内异常不抛出 ----
    print("\n[2] hook 内异常处理")
    class BrokenWorker:
        def submit(self, audio):
            raise RuntimeError("故意抛异常")

    broken_hook = make_ser_hook(BrokenWorker())
    try:
        broken_hook(np.zeros(1600, dtype=np.int16))
        print("   hook 吞掉了异常，没有向上抛")
    except Exception as e:
        print(f"   hook 抛出了异常: {e}")

    # ---- 测试 3: build_ser_pipeline 失败时返回 (None, None) ----
    print("\n[3] build_ser_pipeline 容错")
    worker, hook = build_ser_pipeline(
        model_dir="non_existent_path",
        language="zh",
        enabled=True,
    )
    if worker is None and hook is None:
        print("   路径不存在时返回 (None, None)")
    else:
        print(f"    意外返回: worker={worker}, hook={hook}")

    # ---- 测试 4: language 参数正确传递 ----
    print("\n[4] language 参数传递")
    for lang in ["zh", "en", "ja", "auto", "INVALID_LANG"]:
        worker, hook = build_ser_pipeline(
            model_dir="non_existent_path",   # 故意失败，不真正加载
            language=lang,
            enabled=True,
        )
        # 只验证参数被接受（不会因非法语言而报错）
        print(f"  language={lang:<15s} → 构建返回 {type(worker).__name__}")

    print("\n[完成]")