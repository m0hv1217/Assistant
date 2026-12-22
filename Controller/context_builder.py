#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ContextBuilder —— 把 WorldState 组装成 LLM prompt
"""
from __future__ import annotations

import re
import time

from typing import Optional

from .identity_fusion import describe as describe_speaker
from .prompts import DEFAULT_SYSTEM as SYSTEM_PROMPT, get_prompt_store


MAX_VISUAL_AFFECT_AGE = 10.0
MAX_AUDIO_AFFECT_AGE = 15.0

# 短句/弱情绪过滤阈值
MIN_TEXT_LEN_FOR_EMOTION = 6      # 文本短于此长度时，需要更强 intensity 才写情绪
MIN_INTENSITY_SHORT = 0.7         # 短句的 intensity 门槛
MIN_INTENSITY_LONG = 0.5          # 长句的 intensity 门槛


class ContextBuilder:
    """拼 prompt。

    提示词本身**不在代码里**：主体规则、没有画面时那段、用户消息骨架、字数上限
    都在 `config/prompts/`（见 Controller/prompts.py）。改文件下一句话就生效，
    不用重启控制器；文件被删/写坏时自动退回默认值，不会让助手哑掉。
    `system_prompt` 参数仍然保留：显式传进来就用它（单测/临时覆盖用）。
    """

    def __init__(self, system_prompt: str | None = None, prompt_store=None):
        self._override = system_prompt
        self._prompts = prompt_store or get_prompt_store()

    @property
    def system_prompt(self) -> str:
        """当前生效的系统提示（跟着文件走）。"""
        self._prompts.reload_if_changed()
        return self._override if self._override is not None else self._prompts.system

    @system_prompt.setter
    def system_prompt(self, text: str) -> None:
        # 老的写法 `builder.system_prompt = "..."` 仍然有效（临时覆盖，不写文件）
        self._override = text

    # ========================================================
    # 主接口
    # ========================================================

    def build(self, snapshot: dict,
              user_message: Optional[str] = None,
              vision: bool = False,
              camera: bool = True,
              self_confirmed: bool = False,
              history: Optional[list] = None) -> list[dict]:
        """vision=True：模型自己能看图，场景只写人脸识别结果（不给表情/语气描述）。

        camera=False：本次没有画面（CV 未启用或抓帧失败）——
        必须明说，否则模型会照着系统提示「你能看到镜头前的人」凭空描述。
        """
        scene = self._build_scene_description(snapshot, vision=vision,
                                              camera=camera,
                                              self_confirmed=self_confirmed,
                                              user_text=user_message or "")
        user_text = user_message if user_message is not None else \
            snapshot.get("last_user_utterance", "")

        # 提示词可能在上一句话之后被改过 —— 这里现读一次（只 stat 几个文件）
        store = self._prompts
        store.reload_if_changed()

        # 明确提问 → 给更长；闲聊 → 短一点。两个数字都在 config/prompts/layout.json 里
        asked = bool(re.search(r"[？?]|多少|几点|几号|几个|是不是|能不能|为什么|怎么|什么", user_text or ""))
        limit = store.limit_for(asked)

        # 顺序：之前的对话 → 背景 → 用户说（问题放最后，紧贴生成起点）。
        # 段标题与收尾那句都在 config/prompts/user_card.md 里。
        hist_block = ""
        if history:
            lines = []
            for h in history:
                role = "用户" if h.get("role") == "user" else "助手"
                txt = str(h.get("text") or "").strip().replace("\n", " ")
                if txt:
                    lines.append(f"{role}：{txt[:60]}")
            hist_block = "\n".join(lines)

        user_content = store.render_user(hist_block, scene, user_text, limit)

        system = self._override if self._override is not None else store.system
        if not camera and (store.no_camera or "").strip():
            system += "\n" + store.no_camera.strip()
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ]

    # ========================================================
    # 场景描述
    # ========================================================

    def _build_scene_description(self, snapshot: dict,
                                 vision: bool = False,
                                 camera: bool = True,
                                 self_confirmed: bool = False,
                                 user_text: str = "") -> str:
        lines = []

        # ---- 在场人员 ----
        persons = snapshot.get("present_persons", [])
        known = [p for p in persons if p.get("is_known")]
        unknown = [p for p in persons if not p.get("is_known")]

        if not camera:
            # 没有画面时绝不列人，否则模型会照着旧数据编"镜头里有人"
            lines.append("- 摄像头未启用（这次没有画面）")
        elif known:
            names = []
            for p in known:
                name = p.get("name", "?")
                sim = p.get("similarity", 0.0)
                names.append(f"{name}（相似度 {sim:.2f}）")
            lines.append(f"- 镜头里有：{'、'.join(names)}")
        elif unknown:
            if self_confirmed:
                lines.append("- 镜头里是用户本人（他自己确认过）")
            else:
                lines.append(f"- 镜头里有 {len(unknown)} 个未确认身份的人"
                             f"（可能是用户本人或家人）")
        else:
            lines.append("- 镜头里没有人" if camera else "- 摄像头未启用（这次没有画面）")

        # ---- 说话人（人脸 + 声纹融合，P1）----
        who = describe_speaker(snapshot)
        if who:
            lines.append(f"- 正在说话的是：{who}")
        elif snapshot.get("speaker"):
            lines.append("- 正在说话的人：声音像已登记的人，但置信度不足")

        # 视觉模式下模型自己看得到画面，情绪/语气交给它判断，不再喂文字描述
        # 没有画面时也不喂表情（旧数据会误导模型说"看得出你不高兴"）
        if not vision and camera:
            # ---- 视觉 affect ----
            va = snapshot.get("visual_affect")
            va_age = snapshot.get("visual_affect_age")
            if va and va_age is not None and va_age <= MAX_VISUAL_AFFECT_AGE:
                desc = self._describe_visual_affect(va)
                if desc:
                    lines.append(f"- 表情：{desc}（{va_age:.1f}s 前）")

            # ---- 语音情绪 ----
            aa = snapshot.get("audio_affect")
            aa_age = snapshot.get("audio_affect_age")
            if aa and aa_age is not None and aa_age <= MAX_AUDIO_AFFECT_AGE:
                desc = self._describe_audio_affect(aa)
                if desc:
                    lines.append(f"- 语音语气：{desc}（{aa_age:.1f}s 前）")

        # 家里（手机那边）的结论：只在有内容时写一行
        phone_brief = str(snapshot.get("phone_brief") or "").strip()
        if phone_brief:
            lines.append(f"- 家里（手机那边）：{phone_brief}")

        # 只在问到时间时注入（每句都带时间会被小模型复述成"在 00:59 你问我在吗"）
        try:
            if re.search(r"几点|时间|现在多|什么时候", user_text or ""):
                lines.append("- 现在时间：" + time.strftime("%H:%M"))
        except Exception:
            pass

        return "\n".join(lines)

    # ========================================================
    # 各 modality 的转译
    # ========================================================

    def _describe_visual_affect(self, va: dict) -> str:
        parts = []
        v = va.get("valence_estimate", 0.0)
        a = va.get("arousal_estimate", 0.0)
        smile = va.get("smile_intensity", 0.0)
        brow = va.get("brow_tension", 0.0)

        if v > 0.3 and smile > 0.3:
            parts.append("看起来挺高兴")
        elif v < -0.3 and brow > 0.3:
            parts.append("表情严肃或有些不悦")
        elif v < -0.2:
            parts.append("表情偏负面")
        elif v > 0.2:
            parts.append("表情偏正面")
        else:
            parts.append("表情中性")

        parts.append(f"(valence={v:+.2f}, arousal={a:.2f})")
        return " ".join(parts)

    def _describe_audio_affect(self, aa: dict) -> str:
        """
        语音情绪转译。

        短句/弱情绪过滤（关键）：
            SenseVoice 对短句（如"很不错。"）容易误判为 sad，
            需要过滤掉这类低置信度信号，避免污染 prompt。
        """
        emo = aa.get("emotion", "neutral")
        v = aa.get("valence", 0.0)
        a = aa.get("arousal", 0.0)
        inten = aa.get("intensity", 0.0)
        events = aa.get("events", [])
        text = aa.get("text", "")

        # ---- 短句/弱情绪过滤 ----
        text_len = len(text.strip()) if text else 0
        if text_len < MIN_TEXT_LEN_FOR_EMOTION:
            # 短句：需要明显情绪强度
            if inten < MIN_INTENSITY_SHORT:
                return ""
        else:
            # 长句：正常门槛
            if inten < MIN_INTENSITY_LONG:
                return ""

        # ---- 中性情绪不写 ----
        if emo == "neutral":
            return ""

        emo_cn = {
            "neutral": "中性", "happy": "高兴", "sad": "悲伤",
            "angry": "愤怒", "surprised": "惊讶", "fearful": "恐惧",
            "disgusted": "厌恶",
        }
        desc = emo_cn.get(emo, emo)

        if inten > 0.7:
            desc = f"明显的{desc}"
        elif inten < 0.2:
            desc = f"淡淡的{desc}"

        extra = []
        if "laughter" in events:
            extra.append("有笑声")
        if "crying" in events:
            extra.append("有哭声")
        if "bgm" in events:
            extra.append("有背景音乐")

        base = f"{desc} (valence={v:+.2f}, arousal={a:.2f}, intensity={inten:.2f})"
        if extra:
            base += "，还" + "、".join(extra)
        return base

    # ========================================================
    # 调试
    # ========================================================

    @staticmethod
    def format_for_print(messages: list[dict]) -> str:
        lines = []
        for msg in messages:
            role = msg.get("role", "?")
            content = msg.get("content", "")
            lines.append(f"--- {role} ---")
            lines.append(content)
        return "\n".join(lines)