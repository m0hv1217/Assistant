#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""identity_fusion —— 把「镜头里是谁」和「声音是谁」合成一个说话人判断。

输入是 WorldState.snapshot()，输出一个 dict：
    {
      "name": "张三" | None,
      "source": "face+voice" | "voice" | "face" | "none",
      "confidence": 0.0-1.0,
      "ambiguous": bool,          # 镜头里有多个人，只能猜
      "candidates": [...],        # 候选（name/source/confidence/similarity）
      "note": "镜头里没看到这个人" 等给人看的说明,
    }

设计原则：
  * 只做规则融合，不引入模型；数据不够时返回 name=None，绝不硬猜
  * 人脸有时效（默认 8 秒），声音有时效（默认 30 秒）——过期就降级
  * 声音置信但人不在镜头里 → 仍可确定是谁（背对镜头说话是常见情况）
"""
from __future__ import annotations

import time

FACE_TTL = 8.0          # 人脸结果有效期（秒）
VOICE_TTL = 30.0        # 声纹结果有效期（秒）
FACE_MIN_SIM = 0.45     # 人脸相似度低于此值不采信
VOICE_MIN_SIM = 0.45    # 声纹相似度低于此值不采信


def _candidates(snapshot: dict) -> list[dict]:
    out: list[dict] = []

    faces_age = snapshot.get("faces_age")
    if faces_age is not None and faces_age <= FACE_TTL:
        seen = set()
        for p in snapshot.get("present_persons") or []:
            if not p.get("is_known") or not p.get("name"):
                continue
            sim = float(p.get("similarity") or 0.0)
            if sim < FACE_MIN_SIM:
                continue
            name = str(p["name"])
            if name in seen:
                continue
            seen.add(name)
            out.append({"name": name, "source": "face",
                        "similarity": round(sim, 3),
                        "person_id": p.get("person_id"),
                        "confidence": 0.75 if sim >= 0.55 else 0.6})

    spk = snapshot.get("speaker") or {}
    spk_age = snapshot.get("speaker_age")
    if (spk.get("name") and spk.get("confident")
            and spk_age is not None and spk_age <= VOICE_TTL):
        sim = float(spk.get("similarity") or 0.0)
        if sim >= VOICE_MIN_SIM:
            out.append({"name": str(spk["name"]), "source": "voice",
                        "similarity": round(sim, 3),
                        "person_id": spk.get("person_id"),
                        "confidence": 0.85 if sim >= 0.6 else 0.7})
    return out


def fuse(snapshot: dict, now: float | None = None) -> dict:
    """融合人脸与声纹，给出"现在说话的是谁"。"""
    _ = now  # 预留（时间都在 snapshot 的 age 里）
    cands = _candidates(snapshot)
    empty = {"name": None, "person_id": None, "source": "none", "confidence": 0.0,
             "ambiguous": False, "candidates": [], "note": ""}
    if not cands:
        return empty

    face = [c for c in cands if c["source"] == "face"]
    voice = [c for c in cands if c["source"] == "voice"]

    def _same(a, b) -> bool:
        """有 person_id 就按 id 比（改名也不断档），没有才退回名字比。"""
        if a.get("person_id") and b.get("person_id"):
            return a["person_id"] == b["person_id"]
        return a["name"] == b["name"]

    # ① 声音 + 人脸互相印证
    if voice and face:
        v = voice[0]
        for f in face:
            if _same(f, v):
                return {"name": v["name"], "person_id": v.get("person_id"),
                        "source": "face+voice",
                        "confidence": round(min(0.95, v["confidence"] + 0.1), 2),
                        "ambiguous": len(face) > 1, "candidates": cands,
                        "note": ""}

    # ② 只有声音（人可能背对镜头）
    if voice:
        v = voice[0]
        note = "" if face else "镜头里没看到这个人"
        return {"name": v["name"], "person_id": v.get("person_id"),
                "source": "voice", "confidence": v["confidence"],
                "ambiguous": False, "candidates": cands, "note": note}

    # ③ 只有人脸
    best = max(face, key=lambda c: c["similarity"])
    ambiguous = len(face) > 1
    return {"name": best["name"], "person_id": best.get("person_id"),
            "source": "face", "confidence": best["confidence"],
            "ambiguous": ambiguous, "candidates": cands,
            "note": ("镜头里有多个人，只能猜" if ambiguous else "")}


def describe(snapshot: dict) -> str:
    """给 prompt 用的一句话；认不出返回空串。"""
    r = fuse(snapshot)
    if not r["name"]:
        return ""
    if r["ambiguous"]:
        return f"{r['name']}（可能，镜头里有多个候选）"
    extra = f"，{r['note']}" if r["note"] else ""
    return f"{r['name']}（{r['source']}，置信度 {r['confidence']:.2f}{extra}）"
