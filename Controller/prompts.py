#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""提示词（人设 + 规则 + 用户消息骨架）的外置存储。

为什么要它：原来 `ContextBuilder` 顶部那个 `SYSTEM_PROMPT` 字符串是写死在代码里的，
想改一句"只回一句话、25 字以内"得去改 .py —— 用户明确要求"外置持久化，方便编辑"。

落点（全部在 `config/prompts/` 下，都是普通文本文件，随便用记事本改）：

    system.md      系统提示：人设 + 规则。**改这里最常改的就是它**
    no_camera.md   没有摄像头画面时追加的一段（**清空保存 = 不要这段**；删掉文件会补回默认）
    user_card.md   用户消息的骨架，支持这几个占位：
                     {{history}}      【之前的对话】那一段（没有就自动去掉）
                     {{background}}   【背景】那一段（没有就自动去掉）
                     {{user_text}}    用户这句话（必填）
                     {{limit}}        字数上限（由 layout.json 决定）
    layout.json    两段标题 + 字数上限：
                     history_header / background_header / limit_chat（闲聊）/ limit_ask（提问）

三条行为约定：

1. **热加载**：`ContextBuilder.build()` 每轮调一次 `reload_if_changed()`，只 stat 几个文件，
   改了文件下一句话就生效，不用重启控制器。
2. **缺文件不炸**：文件被删/写坏 → 该段退回代码里的默认值，并在 `warnings` 里说明；
   只有整块都读不到时才会用默认值继续跑（绝不让助手因为提示词文件出事而哑掉）。
3. **写盘是原子的**：保存时先写 `.tmp` 再 `os.replace`，避免控制器读到半个文件。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROMPT_DIR = ROOT / "config" / "prompts"

# ---------------------------------------------------------------- 默认值（文件缺了就用它们）
DEFAULT_SYSTEM = """你是用户家里的语音助手。你的第一职责是回答用户说的话。

规则（按优先级）：
1. **先回答用户的问题**。用户问什么就答什么，与问题无关的信息一律不提。
2. 场景信息只是背景参考。除非用户主动问"你看到了什么"，否则不要提镜头里有谁、不要评论陌生人不陌生人。
3. 用户说"那是我 / 这是我 / 是我"时，按用户说的算，之后把这个人当成用户本人。
4. 不要讲安全说教，不要用"保持距离 / 别担心 / 安心休息"这类套话。
5. 只回一句话：普通闲聊 25 字以内；用户明确提问时可到 40 字。
6. 不确定的事就说不知道，不要编。
"""

DEFAULT_NO_CAMERA = ("【重要】这次没有摄像头画面（未启用或抓不到），"
                     "不要描述镜头里的内容，也不要声称看到了谁或什么；"
                     "只根据用户说的话作答。")

DEFAULT_USER_CARD = """{{history}}{{background}}【用户说】
{{user_text}}

直接回答上面这句话，一句话，{{limit}} 字以内。
"""

# 意图整理器（把 ASR 切碎的几段拼成一句）用的第二个提示词，同样外置
DEFAULT_INTENT = """你是语音助手的"意图整理器"。用户对着麦克风说话，识别结果可能被切成几段、带重复字或缺字。
你的任务：把它们合并成用户真正想说的那一句话。只输出这句话，不要回答，不要解释。

规则：
- 按时间顺序拼接，去掉重复的字词和碎片
- 保留原意和语气，不要改写得更书面
- 看不出完整意图时，输出你最确定的那一句
- 只说一句，不超过 40 字，不要加引号"""

DEFAULT_LAYOUT = {
    "history_header": "【之前的对话】（最近几轮，仅作参考）",
    "background_header": "【背景】（仅供参考；用户没问就别提）",
    "limit_chat": 25,
    "limit_ask": 40,
}

FILES = {
    "system": ("system.md", DEFAULT_SYSTEM),
    "no_camera": ("no_camera.md", DEFAULT_NO_CAMERA),
    "user_card": ("user_card.md", DEFAULT_USER_CARD),
    "intent": ("intent.md", DEFAULT_INTENT),
}


def log(msg: str) -> None:
    print(f"[prompts] {msg}", file=sys.stderr, flush=True)


class PromptStore:
    """读 `config/prompts/` 下的提示词，带热加载与默认值兜底。"""

    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root else PROMPT_DIR
        self.system = DEFAULT_SYSTEM
        self.no_camera = DEFAULT_NO_CAMERA
        self.user_card = DEFAULT_USER_CARD
        self.layout = dict(DEFAULT_LAYOUT)
        self.warnings: list[str] = []
        self._stamp: tuple = ()
        self._loaded_once = False
        self.ensure_seeded()
        self.reload_if_changed(force=True)

    # ------------------------------------------------ 文件
    def ensure_seeded(self) -> None:
        """缺哪个文件就补哪个（用默认值写出来），保证每一项都有东西可编辑。

        已有文件**绝不动**：他只改了一句也会原样保留。
        """
        try:
            created = []
            self.root.mkdir(parents=True, exist_ok=True)
            for key, (name, default) in FILES.items():
                p = self.root / name
                if not p.is_file():
                    p.write_text(default + ("" if default.endswith("\n") else "\n"),
                                 encoding="utf-8", newline="\n")
                    created.append(name)
            lay = self.root / "layout.json"
            if not lay.is_file():
                lay.write_text(json.dumps(DEFAULT_LAYOUT, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8", newline="\n")
                created.append("layout.json")
            if created:
                log(f"已生成默认提示词文件：{'、'.join(created)}（在 {self.root}）")
        except Exception as e:
            log(f"生成默认提示词失败（不影响运行）：{type(e).__name__}: {e}")

    def _files(self) -> list[Path]:
        # 按 FILES 自动列（加一个提示词文件不用再改这里）—— 2026-12-05 就是漏了 intent.md
        return [self.root / name for name, _ in FILES.values()] + [self.root / "layout.json"]

    def _stamp_now(self) -> tuple:
        out = []
        for p in self._files():
            try:
                st = p.stat()
                out.append((p.name, int(st.st_mtime), st.st_size))
            except OSError:
                out.append((p.name, 0, 0))
        return tuple(out)

    def reload_if_changed(self, force: bool = False) -> bool:
        """文件变了才重读（每轮调用，只 stat 四个文件）。返回是否真的重读了。"""
        stamp = self._stamp_now()
        if not force and self._loaded_once and stamp == self._stamp:
            return False
        self._stamp = stamp
        self._loaded_once = True
        warns: list[str] = []

        for key, (name, default) in FILES.items():
            path = self.root / name
            try:
                text = path.read_text(encoding="utf-8") if path.is_file() else ""
            except Exception as e:
                warns.append(f"{name} 读取失败（{type(e).__name__}），用默认值")
                text = ""
            if not text.strip():
                if key == "no_camera" and path.is_file():
                    # 这一段是"可选追加"：文件留空 = 这次不追加（用户主动清空就是这个意思，
                    # 不能再把默认文案变回来）。删掉文件才会在下次启动时补回默认。
                    setattr(self, key, "")
                else:
                    if path.is_file():
                        warns.append(f"{name} 是空的，用默认值")
                    setattr(self, key, default)
            else:
                setattr(self, key, text if key != "no_camera" else text.strip())

        layout_path = self.root / "layout.json"
        layout = dict(DEFAULT_LAYOUT)
        if layout_path.is_file():
            try:
                raw = json.loads(layout_path.read_text(encoding="utf-8") or "{}")
                for k in DEFAULT_LAYOUT:
                    if k in raw:
                        layout[k] = raw[k]
                try:
                    layout["limit_chat"] = int(layout["limit_chat"])
                    layout["limit_ask"] = int(layout["limit_ask"])
                except Exception:
                    warns.append("layout.json 的 limit_* 不是整数，用默认 25/40")
                    layout["limit_chat"] = DEFAULT_LAYOUT["limit_chat"]
                    layout["limit_ask"] = DEFAULT_LAYOUT["limit_ask"]
            except Exception as e:
                warns.append(f"layout.json 解析失败（{type(e).__name__}），用默认值")
        self.layout = layout

        if "{{user_text}}" not in self.user_card:
            warns.append("user_card.md 里没有 {{user_text}} 占位，已自动补在末尾")
            self.user_card += "\n{{user_text}}"

        self.warnings = warns
        for w in warns:
            log(w)
        return True

    # ------------------------------------------------ 取值
    def limit_for(self, asked: bool) -> int:
        return int(self.layout["limit_ask"] if asked else self.layout["limit_chat"])

    def render_user(self, history_block: str, background_block: str,
                    user_text: str, limit: int) -> str:
        """把骨架渲染成真实的用户消息（空的段连同标题一起消失）。"""
        hist = ""
        if history_block.strip():
            head = str(self.layout.get("history_header") or "").strip()
            hist = (head + "\n" if head else "") + history_block.strip() + "\n\n"
        back = ""
        if background_block.strip():
            head = str(self.layout.get("background_header") or "").strip()
            back = (head + "\n" if head else "") + background_block.strip() + "\n\n"
        text = (self.user_card
                .replace("{{history}}", hist)
                .replace("{{background}}", back)
                .replace("{{user_text}}", (user_text or "").strip())
                .replace("{{limit}}", str(limit)))
        # 压掉占位替换出来的多余空行
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        return text.strip()

    # ------------------------------------------------ 给界面用
    def snapshot(self) -> dict:
        self.reload_if_changed()
        files = {}
        for key, (name, default) in FILES.items():
            p = self.root / name
            files[key] = {"name": name,
                          "path": str(p),
                          "exists": p.is_file(),
                          "text": getattr(self, key),
                          "default": default}
        return {"ok": True,
                "dir": str(self.root),
                "files": files,
                "layout": dict(self.layout),
                "default_layout": dict(DEFAULT_LAYOUT),
                "warnings": list(self.warnings)}

    def save(self, *, system: str | None = None, no_camera: str | None = None,
             user_card: str | None = None, layout: dict | None = None,
             intent: str | None = None) -> dict:
        """保存到文件（原子写），随后重新加载。只写传进来的那几项。"""
        self.root.mkdir(parents=True, exist_ok=True)
        changed = []

        def _write(name: str, text: str) -> None:
            tmp = self.root / (name + ".tmp")
            tmp.write_text(text, encoding="utf-8", newline="\n")
            os.replace(tmp, self.root / name)
            changed.append(name)

        if system is not None:
            _write(FILES["system"][0], system.rstrip("\n") + "\n")
        if no_camera is not None:
            _txt = (no_camera or "").strip()
            # 空 = 写一个空文件（意思是"不要这段"），别写成空行再被当成"是空的，用默认值"
            _write(FILES["no_camera"][0], (_txt + "\n") if _txt else "")
        if user_card is not None:
            _write(FILES["user_card"][0], user_card.rstrip("\n") + "\n")
        if intent is not None:
            _write(FILES["intent"][0], intent.strip() + "\n")
        if layout:
            merged = dict(DEFAULT_LAYOUT)
            merged.update({k: v for k, v in layout.items() if k in DEFAULT_LAYOUT})
            _write("layout.json", json.dumps(merged, ensure_ascii=False, indent=2) + "\n")

        self.reload_if_changed(force=True)
        return {"ok": True, "changed": changed, "warnings": list(self.warnings)}

    def reset(self) -> dict:
        """恢复默认（把四个 md 与 layout.json 写回默认内容）。"""
        return self.save(system=DEFAULT_SYSTEM, no_camera=DEFAULT_NO_CAMERA,
                         user_card=DEFAULT_USER_CARD, intent=DEFAULT_INTENT,
                         layout=DEFAULT_LAYOUT)


_STORE: PromptStore | None = None


def get_prompt_store() -> PromptStore:
    global _STORE
    if _STORE is None:
        _STORE = PromptStore()
    return _STORE
