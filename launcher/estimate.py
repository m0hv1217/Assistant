# -*- coding: utf-8 -*-
"""硬件探测 + 资源占用估算（纯计算，便于单测）。

估算口径（都是 2026-10-22 在本机实测后回归出来的）：
  * 显存基线（桌面/驱动）约 0.66 GB —— 单独列出，不算进任何组件
  * LLM 全上卡（-ngl 99）时，显存 ≈ 模型体积 × 0.9 + 上下文/4096 × 0.09 GB
      - 1B-F16 2.02GB + ctx4096 实测 1.72GB（2381-658）
      - 2B-Q8  2.50GB + ctx4096 实测 2.50GB（3155-658）
    部分上卡时按层数比例分摊，其余落到内存
  * py-feat：走 GPU 约 0.45 GB 显存；走 CPU 约 0.5 GB 内存
  * insightface buffalo_l 约 0.35 GB 内存，antelopev2 约 0.55 GB
  * YOLO（yolo11n/yolo26m 级别）约 0.35 GB，走 CPU
  * ASR：sherpa 识别模型约 0.18 GB，SenseVoice SER 约 0.28 GB，声纹 CAM++ 约 0.10 GB
  * TTS（env-ai 里的 MOSS，纯 CPU）约 0.9 GB 内存
数值是**估算**，界面上会标出来，不和实测混淆。
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
from pathlib import Path

GB = 1024 ** 3

# ---- 实测锚点 ----
DESKTOP_VRAM_GB = 0.66
VRAM_SAFETY_GB = 0.30     # 还要给运行时/驱动留的余量
KV_GB_PER_4096 = 0.09
LLM_VRAM_RATIO = 1.0      # 宁高勿低：按模型体积全额算显存

FACE_RAM = {"buffalo_l": 0.35, "antelopev2": 0.55}
AFFECT_VRAM = 0.45
AFFECT_RAM = 0.50
YOLO_RAM = 0.35
ASR_RAM_BASE = 0.18
SER_RAM = 0.28
SPEAKER_RAM = 0.10
TTS_RAM = 0.90


def detect_vram() -> dict:
    """返回 {total_gb, used_gb, free_gb, name}；没有显卡时 total=0。"""
    exe = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,memory.total,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line = (out.stdout or "").strip().splitlines()[0]
        name, total, used = [x.strip() for x in line.split(",")[:3]]
        t, u = float(total) / 1024.0, float(used) / 1024.0
        return {"name": name, "total_gb": round(t, 2),
                "used_gb": round(u, 2), "free_gb": round(t - u, 2)}
    except Exception:
        return {"name": "", "total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0}


def detect_cpu() -> dict:
    """返回 {name, cores}；优先读注册表里的型号名（platform.processor() 太笼统）。"""
    name = ""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
        name = str(winreg.QueryValueEx(key, "ProcessorNameString")[0])
    except Exception:
        name = ""
    if not name:
        try:
            import platform

            name = platform.processor() or ""
        except Exception:
            name = ""
    return {"name": " ".join(name.split()), "cores": os.cpu_count() or 0}


def detect_ram() -> dict:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    try:
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        return {"total_gb": round(st.ullTotalPhys / GB, 2),
                "free_gb": round(st.ullAvailPhys / GB, 2)}
    except Exception:
        return {"total_gb": 0.0, "free_gb": 0.0}


def _size_gb(path: str | Path | None) -> float:
    try:
        p = Path(path)
        return round(p.stat().st_size / GB, 2) if p.is_file() else 0.0
    except Exception:
        return 0.0


def estimate(cfg: dict, models: dict) -> dict:
    """按配置算出每个组件占多少显存/内存。

    cfg = {
      "services": {"cv": bool, "asr": bool, "llm": bool, "tts": bool},
      "llm": {"model_path": str, "ngl": int, "ctx": int},
      "cv": {"face": "buffalo_l", "affect": bool, "affect_device": "cpu"|"cuda",
             "yolo": bool},
      "asr": {"ser": bool, "speaker": bool},
    }
    models = {"llm_size_gb": float}  # 可选覆盖
    """
    svc = cfg.get("services", {})
    parts: list[dict] = []

    # ---- LLM ----
    if svc.get("llm"):
        llm = cfg.get("llm", {})
        size = models.get("llm_size_gb") or _size_gb(llm.get("model_path"))
        ngl = int(llm.get("ngl") or 0)
        ctx = int(llm.get("ctx") or 4096)
        full_vram = size * LLM_VRAM_RATIO + ctx / 4096.0 * KV_GB_PER_4096
        ratio = max(0.0, min(1.0, ngl / 99.0))
        vram = round(full_vram * ratio, 2)
        ram = round(size * (1 - ratio) + 0.25, 2)
        parts.append({"name": "LLM 推理", "vram": vram, "ram": ram,
                      "note": f"{size:.2f}GB 模型 / ctx{ctx} / ngl{ngl}",
                      "basis": "实测回归"})

    # ---- CV ----
    if svc.get("cv"):
        cv = cfg.get("cv", {})
        face = cv.get("face") or "buffalo_l"
        ram = FACE_RAM.get(face, 0.4) + 0.20          # + 运行时/摄像头
        vram = 0.0
        note = f"人脸 {face}"
        if cv.get("affect"):
            if (cv.get("affect_device") or "cpu") == "cuda":
                vram += AFFECT_VRAM
                note += " + 表情(GPU)"
            else:
                ram += AFFECT_RAM
                note += " + 表情(CPU)"
        if cv.get("yolo"):
            ram += YOLO_RAM
            note += " + YOLO"
        parts.append({"name": "CV 视觉", "vram": round(vram, 2),
                      "ram": round(ram, 2), "note": note, "basis": "估算"})

    # ---- ASR ----
    if svc.get("asr"):
        asr = cfg.get("asr", {})
        ram = ASR_RAM_BASE + 0.15                     # 识别模型 + 采集
        note = "识别"
        if asr.get("ser"):
            ram += SER_RAM
            note += " + 语音情绪"
        if asr.get("speaker"):
            ram += SPEAKER_RAM
            note += " + 声纹"
        parts.append({"name": "ASR 语音", "vram": 0.0, "ram": round(ram, 2),
                      "note": note, "basis": "估算"})

    # ---- TTS ----
    if svc.get("tts"):
        parts.append({"name": "TTS 播报", "vram": 0.0, "ram": TTS_RAM,
                      "note": "纯 CPU（MOSS）", "basis": "估算"})

    # ---- Controller ----
    if any(svc.get(k) for k in ("cv", "asr")):
        parts.append({"name": "Controller", "vram": 0.0, "ram": 0.25,
                      "note": "事件汇总 + WebUI", "basis": "估算"})

    total_vram = round(sum(p["vram"] for p in parts), 2)
    total_ram = round(sum(p["ram"] for p in parts), 2)
    vram = detect_vram()
    ram = detect_ram()

    vram_cap = vram["total_gb"] or 0.0
    ram_cap = ram["total_gb"] or 0.0
    # 显存要留出桌面基线；内存留 15% 给系统
    vram_budget = (round(vram_cap - DESKTOP_VRAM_GB - VRAM_SAFETY_GB, 2)
                   if vram_cap else 0.0)
    ram_budget = round(ram_cap * 0.85, 2) if ram_cap else 0.0

    return {
        "parts": parts,
        "total_vram_gb": total_vram,
        "total_ram_gb": total_ram,
        "vram": vram, "ram": ram,
        "cpu": detect_cpu(),
        "vram_budget_gb": vram_budget,
        "ram_budget_gb": ram_budget,
        "over_vram": bool(vram_budget) and total_vram > vram_budget,
        "over_ram": bool(ram_budget) and total_ram > ram_budget,
    }
