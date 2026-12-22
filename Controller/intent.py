# -*- coding: utf-8 -*-
"""意图整理器：把被 ASR 切碎的几段话交给小模型拼成一句（2026-10-23）。

为什么要它：实测 ASR 会把一句「跟我一起念吃葡萄不吐葡萄皮…」切成
「跟我」/「一起念吃葡萄不吐葡萄皮，不吃葡萄倒吐葡萄皮」两段，
按时间窗口合并救不了这种语义级碎片。

做法：复用**同一个** llama-server（`-np 2` 双槽），先用 60 token 的短提示
把最近几段识别结果拼成一句，再交给主流程回答。实测 0.15–1.3 秒。
"""
from __future__ import annotations

import time

from .prompts import DEFAULT_INTENT as SYSTEM, get_prompt_store


def _system_prompt() -> str:
    """意图整理器的提示词也是外置的（config/prompts/intent.md），改完下一句就用新的。"""
    store = get_prompt_store()
    store.reload_if_changed()
    return store.intent or SYSTEM


def _build_user(fragments: list[str]) -> str:
    lines = [f"- {f}" for f in fragments if f and f.strip()]
    return "识别片段（按时间）：\n" + "\n".join(lines)


def normalize_intent(llm_client, fragments: list[str],
                     max_chars: int = 120) -> tuple[str, float, bool]:
    """返回 (整理后的句子, 耗时, 是否采纳)。

    失败/空结果时返回 ("", 耗时, False)，调用方应回退到原始文本——
    这个模块**绝不能**把正常的对话搞坏。
    """
    frags = [f.strip() for f in fragments if f and f.strip()]
    if not frags:
        return "", 0.0, False
    # 只有一段很干净的话，不值得多花 0.2 秒
    if len(frags) == 1:
        # 只有一段、而且不是明显碎片（≥6 字）→ 没必要多花这 0.2 秒
        if len(frags[0]) >= 6:
            return "", 0.0, False

    t0 = time.time()
    try:
        out = llm_client.chat(
            [
                {"role": "system", "content": _system_prompt()},
                {"role": "user", "content": _build_user(frags)},
            ],
            max_tokens=60,
            temperature=0.1,
        )
    except Exception as e:
        print(f"[Intent] 整理失败（回退原文）: {type(e).__name__}: {e}")
        return "", time.time() - t0, False

    text = (out or "").strip().strip('"').strip("“”")
    text = text.replace("\n", " ").strip()
    if not text or len(text) > max_chars:
        return "", time.time() - t0, False
    return text, time.time() - t0, True
