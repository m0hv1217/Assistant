#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
SpeakerBridge —— 声纹识别到 Stream ASR 的桥接

职责：
    1. 持有 SpeakerExtractor + SpeakerRegistry（单例）
    2. 提供"从一段音频提取 speaker 信息"的接口
    3. 供 StreamSession 在 ASR final 时调用

设计：
    - 惰性加载：第一次调用时才初始化
    - 线程安全：加锁
    - 优雅降级：加载失败 / 提取失败 → 返回 None
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np

from .config import SpeakerConfig


# ============================================================
# 全局单例
# ============================================================

_bridge: Optional["SpeakerBridge"] = None
_bridge_lock = threading.Lock()


def get_bridge(cfg: Optional[SpeakerConfig] = None) -> "SpeakerBridge":
    """获取全局单例（线程安全）"""
    global _bridge
    with _bridge_lock:
        if _bridge is None:
            _bridge = SpeakerBridge(cfg or SpeakerConfig())
        return _bridge


# ============================================================
# SpeakerBridge
# ============================================================

class SpeakerBridge:
    """声纹识别的统一入口"""

    def __init__(self, cfg: SpeakerConfig):
        self.cfg = cfg
        self._extractor = None
        self._registry = None
        self._init_failed = False
        self._init_lock = threading.Lock()

        # 统计
        self.total_queries = 0
        self.total_matched = 0
        self.total_confident = 0
        self.total_unknown = 0
        self.total_failed = 0

    # ========================================================
    # 惰性初始化
    # ========================================================

    @staticmethod
    def _ensure_project_root_on_path():
        """把项目根塞进 sys.path，认人时才能 import 项目根的 profiles 包。

        ASR 服务的工作目录是 ASR/，默认搜不到项目根的 `profiles`；
        没有这一步，`get_profile_store()` 会抛 ModuleNotFoundError，
        然后静默退回那个空的老库 —— 用户看到的就是"认不出我"。
        """
        try:
            import sys

            from pathlib import Path

            root = Path(__file__).resolve().parents[2]
            if str(root) not in sys.path:
                sys.path.append(str(root))
        except Exception:
            pass

    def _ensure_initialized(self):
        if self._extractor is not None or self._init_failed:
            return
        with self._init_lock:
            if self._extractor is not None or self._init_failed:
                return
            self._ensure_project_root_on_path()
            try:
                # 2026-12-04 修（重要）：原来整个初始化代码块都写在下面这个
                # `except ModuleNotFoundError:` 分支里 —— 从 ASR/ 目录启动时
                # `speaker.extractor` 本来就能导入，于是 except 根本不执行，
                # 提取器/注册表永远是空的，identify() 每次都在「提取器是空」
                # 那一步静默返回 None。表现就是：录了 15 段声纹，喊半天一句
                # 都认不出来，日志里连一行 SpeakerBridge 都没有。
                try:
                    from speaker.extractor import SpeakerExtractor
                    from speaker.registry import SpeakerRegistry
                except ModuleNotFoundError:      # 不在 ASR/ 目录下运行时（如从项目根导入）
                    from ASR.speaker.extractor import SpeakerExtractor
                    from ASR.speaker.registry import SpeakerRegistry

                print(f"[SpeakerBridge] 初始化声纹模块...")
                t0 = time.time()

                self._extractor = SpeakerExtractor(
                    model_path=self.cfg.resolve_model_path(),
                    sample_rate=16000,
                    num_threads=self.cfg.num_threads,
                    provider=self.cfg.provider,
                )
                # 触发模型加载
                dummy = np.zeros(16000, dtype=np.int16)
                self._extractor.extract(dummy)

                if not self._extractor.is_loaded:
                    print("[SpeakerBridge] extractor 未成功加载")
                    self._init_failed = True
                    return

                self._registry = SpeakerRegistry(
                    data_dir=self.cfg.resolve_data_dir(),
                    threshold=self.cfg.threshold,
                    confident_threshold=self.cfg.confident_threshold,
                )

                elapsed = time.time() - t0
                print(f"[SpeakerBridge] 初始化完成，耗时 {elapsed:.1f}s  "
                      f"(dim={self._extractor.embedding_dim}, "
                      f"注册 {self._registry.matcher.num_persons} 人)")

            except Exception as e:
                print(f"[SpeakerBridge] 初始化失败: {type(e).__name__}: {e}")
                self._init_failed = True

    # ========================================================
    # 主接口
    # ========================================================

    def identify(self, audio_int16: np.ndarray) -> Optional[dict]:
        """
        对一段音频做声纹识别。

        返回：
            {
                "speaker": "张三" | None,
                "similarity": 0.85,
                "is_known": True,
                "is_confident": True,
                "gender": "M",
                "age": 24,
                "duration_sec": 3.5,
            }
            或 None（未启用/失败）
        """
        if not self.cfg.enable:
            return None

        self._ensure_initialized()
        if self._extractor is None or self._registry is None:
            return None

        self.total_queries += 1

        # 提取声纹
        emb = self._extractor.extract(audio_int16)
        if emb is None:
            self.total_failed += 1
            return None

        # 匹配
        result = self._registry.match(emb)

        # 2026-12-03：优先用「人物档案」库（persons.store）——它按 person_id 认人，
        # 改名不会断档，而且支持一个人多段样本。档案库为空时才退回旧 registry。
        hit = None
        try:
            from profiles.store import get_profile_store

            h = get_profile_store().match_voice(emb, min_sim=0.45)
            if h.get("person_id"):
                hit = h
        except Exception as e:
            print(f"[SpeakerBridge] 人物档案库不可用，退回旧库：{type(e).__name__}: {e}")

        if hit is not None:
            self.total_matched += 1
            if hit["sim"] >= 0.6:
                self.total_confident += 1
            else:
                self.total_unknown += 1
            try:
                from profiles.store import get_profile_store as _gs

                _gs().log_event(hit["person_id"], "voice", hit["sim"], True)
            except Exception:
                pass
            return {
                "speaker": hit["name"],
                "person_id": hit["person_id"],
                "similarity": hit["sim"],
                "is_known": True,
                "is_confident": hit["sim"] >= 0.6,
                "gender": result.gender,
                "age": result.age,
                "duration_sec": round(len(audio_int16) / 16000.0, 2),
            }

        if result.is_known:
            self.total_matched += 1
            if result.is_confident:
                self.total_confident += 1
        else:
            self.total_unknown += 1

        return {
            "speaker": result.name,
            "person_id": None,
            "similarity": round(result.similarity, 3),
            "is_known": result.is_known,
            "is_confident": result.is_confident,
            "gender": result.gender,
            "age": result.age,
            "duration_sec": round(len(audio_int16) / 16000.0, 2),
        }

    # ========================================================
    # 注册 / 管理（供 API 调用）
    # ========================================================

    def register(self, name: str, audio_int16: np.ndarray,
                 gender: str = "?", age: int = 0) -> Optional[dict]:
        """
        注册一段声纹样本。

        返回：
            {"ok": True, "name": ..., "num_samples": N}
            或 None（失败）
        """
        self._ensure_initialized()
        if self._extractor is None or self._registry is None:
            return None

        emb = self._extractor.extract(audio_int16)
        if emb is None:
            return None

        try:
            path, count = self._registry.register(
                name=name, embedding=emb, gender=gender, age=age,
            )
            return {
                "ok": True,
                "name": name,
                "num_samples": count,
                "emb_path": str(path),
            }
        except Exception as e:
            print(f"[SpeakerBridge] 注册失败: {type(e).__name__}: {e}")
            return None

    def list_persons(self) -> list[dict]:
        self._ensure_initialized()
        if self._registry is None:
            return []
        return [
            {
                "name": r.name,
                "gender": r.gender,
                "age": r.age,
                "num_samples": r.num_samples,
                "created_at": r.created_at,
            }
            for r in self._registry.list_persons()
        ]

    def delete(self, name: str) -> bool:
        self._ensure_initialized()
        if self._registry is None:
            return False
        return self._registry.delete(name)

    # ========================================================
    # 诊断
    # ========================================================

    def stats(self) -> dict:
        base = {
            "enable": self.cfg.enable,
            "initialized": self._extractor is not None,
            "init_failed": self._init_failed,
            "total_queries": self.total_queries,
            "total_matched": self.total_matched,
            "total_confident": self.total_confident,
            "total_unknown": self.total_unknown,
            "total_failed": self.total_failed,
        }
        if self._extractor is not None:
            base["extractor"] = self._extractor.stats()
        if self._registry is not None:
            base["num_persons"] = self._registry.matcher.num_persons
            base["num_vectors"] = self._registry.matcher.num_vectors
        return base