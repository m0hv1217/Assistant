# -*- coding: utf-8 -*-
"""启动器配置：读写 config/launcher.json，扫描模型/音色，写回 active_models.json 与 yaml。

2026-10-22 扩展：
  * LLM 支持多目录扫描（默认 llamacpp 根 + launcher.json 的 model_dirs），也可指定绝对路径
  * 自动识别视觉模型：同目录的 mmproj-*.gguf 作为投影器一并返回，并计入显存
  * TTS 音色从 MOSS 运行时源码扫描（实际 15 个预置音色）
  * ASR 模型带区别说明（流式/离线、标点、语言）
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config"
LAUNCHER_JSON = CONFIG / "launcher.json"
ACTIVE_JSON = CONFIG / "active_models.json"
CV_YAML = CONFIG / "cv.yaml"
ASR_YAML = CONFIG / "asr.yaml"
LLAMACPP = Path(r"<LLAMACPP>")
TTS_RUNTIME = Path(r"<ENV_AI>"
                   r"\project\TTS\MOSS-TTS-Nano\moss_tts_nano_runtime.py")

# 离线识别（整段音频一次性识别）：只服务「单独调用」（/api/solo/asr），
# 和上面那个「流式识别」是两条互不影响的口 —— Qwen3-ASR 是 GGUF，只能整段跑、
# CPU 还比实时慢一倍，接不进「边听边出字」，所以不塞进流式下拉，单独一行让人看得见。
QWEN_ASR_DIR = LLAMACPP / "ggml-org_Qwen3-ASR-1.7B-GGUF"
WHISPER_ASR_DIR = ROOT / "ASR" / "models" / "sherpa-onnx-whisper-small"

VRAM_TOTAL_GB = 4.0
VRAM_RESERVE_GB = 0.96          # 桌面 0.66 + 安全余量 0.30

DEFAULTS = {
    "version": 1,
    "services": {"cv": True, "asr": True, "llm": False, "tts": False},
    "llm": {
        "model": "minicpm5-1b-f16.gguf",
        "model_path": "",
        "mmproj_path": "",
        "draft_path": "",
        "ngl": 99,
        "ctx": 4096,
        "fa": True,
        "reasoning_budget": 0,      # 0 = 关闭思考
        "parallel": 2,          # llama-server 并发槽：意图整理 + 正式回答
        "context_turns": 10,
        "context_ttl_sec": 300,
        "vision_mode": "auto",      # auto=模型支持就开 / on=强制开 / off=不自动开
        # 模型来源：local=本机 llama-server（默认）；openai=任意 OpenAI 兼容外部 API
        "backend": "local",
        "api_base": "",              # 例 https://api.deepseek.com
        "api_key": "",               # 密钥（明文存本机，界面只显示打码）
        "api_model": "",             # 例 deepseek-chat
    },
    "model_dirs": [],
    "cv": {"affect": True, "yolo": False},
    "asr": {"ser": True, "speaker": True, "offline_engine": "auto"},
    "tts": {"voice": "Yuewen", "speak": True, "output_device": "", "engine": "moss"},
    "start_order": "vision",
    "lang": "zh",
    "preset": "平衡",
}


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def mask_key(key: str) -> str:
    """密钥打码：sk-…abcd（界面和日志都用这个，绝不回显明文）。"""
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "***"
    return f"{k[:3]}…{k[-4:]}"


def load_launcher() -> dict:
    data = _read_json(LAUNCHER_JSON, {})
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in (data or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def save_launcher(data: dict) -> dict:
    cur = load_launcher()
    for k, v in (data or {}).items():
        if isinstance(v, dict) and isinstance(cur.get(k), dict):
            cur[k].update(v)
        else:
            cur[k] = v
    _write_json(LAUNCHER_JSON, cur)
    return cur


# ---------------------------------------------------------------- LLM 扫描


def _model_roots(extra_dirs: list[str] | None = None) -> list[Path]:
    cfg = load_launcher()
    roots: list[Path] = [LLAMACPP]
    for d in list(cfg.get("model_dirs") or []) + list(extra_dirs or []):
        try:
            p = Path(d)
        except Exception:
            continue
        if p.is_dir() and p not in roots:
            roots.append(p)
    return roots


# 实测显存/速度（2026-10-22，<GPU> 4GB，桌面基线 424 MiB，ctx 见括号）
# 公式只用来兜底；有过实测的优先用实测值，避免"估算偏低导致误判能同开"
MEASURED = {
    "minicpm5-1b-f16.gguf":            {"vram_gb": 1.82, "tps": 34.7, "ready_s": 3.5, "ctx": 4096},
    "MiniCPM5-2B-Q8_0.gguf":           {"vram_gb": 2.49, "tps": 29.5, "ready_s": 4.5, "ctx": 4096},
    "Hy-MT2-1.8B-Q8_0.gguf":           {"vram_gb": 2.13, "tps": 37.6, "ready_s": 3.6, "ctx": 4096},
    "MiniCPM-V-4_6-F16.gguf":          {"vram_gb": 2.59, "tps": 23.8, "ready_s": 8.8, "ctx": 2048},
    "MiniCPM-V-4_7-1B-F16.gguf":       {"vram_gb": 3.19, "tps": 23.1, "ready_s": 10.9, "ctx": 2048},
}

# 角色/用途：光看文件名看不出"能不能当聊天模型用"
ROLE = {
    "minicpm5-1b-f16.gguf":      ("聊天主力", "全思考模型，必须关思考；回复短、最快"),
    "MiniCPM5-2B-Q8_0.gguf":     ("聊天（更聪明）", "比 1B 稳，但慢一些、显存多 0.7GB"),
    "Hy-MT2-1.8B-Q8_0.gguf":     ("翻译专用", "机器翻译模型，不适合闲聊问答"),
    "MiniCPM-V-4_6-F16.gguf":    ("视觉（可同开）", "看图说话；聊天会啰嗦、不听一句话约束"),
    "MiniCPM-V-4_7-1B-F16.gguf": ("视觉（仅单独跑）", "带草稿加速；正文有 </think>、无图会瞎描述"),
    "Qwen3VL-4B-Instruct-Q8_0.gguf":              ("视觉（装不下）", "4GB 卡放不下"),
    "Qwen3-VL-8B-Thinking-abliterated.Q4_K_M.gguf": ("视觉（装不下）", "4GB 卡放不下"),
    "jamba-reasoning-3b-F16.gguf":                ("推理（装不下）", "4GB 卡放不下"),
    "Qwen3-14B-claude-sonnet-4.5-high-reasoning-distill-Q3_K_M.gguf": ("聊天（装不下）", "蒸馏推理模型，4GB 卡放不下"),
    "Llama-Joycaption-Beta-One-Hf-Llava-Q8_0.gguf": ("图像描述（装不下）", "4GB 卡放不下"),
}


def _role_of(name: str) -> tuple[str, str]:
    if name in ROLE:
        return ROLE[name]
    low = name.lower()
    if "joycaption" in low:
        return "图像描述", "专门写图片说明的模型"
    if "vl" in low:
        return "视觉", "多模态"
    if "jamba" in low or "reasoning" in low:
        return "推理", "推理型模型"
    if "mt" in low or "translat" in low:
        return "翻译专用", "机器翻译模型"
    return "聊天", ""


def _is_draft(name: str) -> bool:
    """草稿模型（投机解码用）：dspark-* / *draft*，**不能单独当聊天模型**。"""
    n = name.lower()
    return n.startswith("dspark-") or "dspark" in n or "-draft" in n


def _find_draft(folder: Path, main_stem: str) -> Path | None:
    """同目录找与主模型配对的草稿模型（去掉量化后缀后比对名字）。"""
    base = main_stem.lower()
    for suf in ("-q8_0", "-q4_k_m", "-q5_k_m", "-q6_k", "-q3_k_m", "-f16", "-bf16"):
        if base.endswith(suf):
            base = base[: -len(suf)]
            break
    cands = []
    try:
        for f in folder.glob("*.gguf"):
            if not _is_draft(f.name):
                continue
            stem = f.name.lower().replace("dspark-", "").rsplit(".gguf", 1)[0]
            for suf in ("-q8_0", "-q4_k_m", "-q5_k_m", "-q6_k", "-q3_k_m", "-f16", "-bf16"):
                if stem.endswith(suf):
                    stem = stem[: -len(suf)]
                    break
            if stem == base or stem.startswith(base) or base.startswith(stem):
                cands.append(f)
    except Exception:
        pass
    return max(cands, key=lambda x: x.stat().st_size) if cands else None


def _find_mmproj(folder: Path) -> Path | None:
    try:
        cands = [p for p in folder.glob("*.gguf") if "mmproj" in p.name.lower()]
        if cands:
            return max(cands, key=lambda p: p.stat().st_size)
    except Exception:
        pass
    return None


def list_llm_models(extra_dirs: list[str] | None = None) -> list[dict]:
    roots = _model_roots(extra_dirs)
    out: list[dict] = []
    seen: set[str] = set()
    budget = round(VRAM_TOTAL_GB - VRAM_RESERVE_GB, 2)
    for root in roots:
        try:
            files = sorted(root.rglob("*.gguf"))
        except Exception:
            continue
        for f in files:
            low = f.name.lower()
            if "mmproj" in low:
                continue
            if _is_draft(low):          # 草稿模型不单独列出（会配对到主模型）
                continue
            if "asr" in low:
                continue
            key = str(f).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                gb = round(f.stat().st_size / 1024 ** 3, 2)
            except Exception:
                continue
            mmproj = _find_mmproj(f.parent)
            mm_gb = round(mmproj.stat().st_size / 1024 ** 3, 2) if mmproj else 0.0
            draft = _find_draft(f.parent, f.stem)
            dr_gb = round(draft.stat().st_size / 1024 ** 3, 2) if draft else 0.0
            measured = MEASURED.get(f.name) or MEASURED.get(f.name.replace("-Q3_K_M", ""))
            need = round(measured["vram_gb"], 2) if measured else round(gb + mm_gb + dr_gb + 0.09, 2)
            basis = "实测" if measured else "估算"
            vision = mmproj is not None
            role, role_note = _role_of(f.name)
            bits = [role]
            if measured:
                bits.append(f"实测 {measured['vram_gb']:.2f}GB / {measured['tps']:.0f} tok/s / 就绪 {measured['ready_s']:.0f}s")
            if vision:
                bits.append((f"+{mm_gb:.2f}GB 投影器") if role.startswith("视觉")
                            else f"视觉（+{mm_gb:.2f}GB 投影器）")
            if draft:
                bits.append(f"草稿加速（+{dr_gb:.2f}GB）")
            # 三档：能同开 / 只能单独跑 / 装不下
            solo_budget = round(VRAM_TOTAL_GB - 0.66 - 0.10, 2)   # 3.24
            if need <= budget:
                fit = "co"
            elif need <= solo_budget + 0.36:                      # 约 3.60，实测 4.7 单独能跑
                fit = "solo"
                if "单独" not in role:
                    bits.append("只能单独跑（关掉 CV/表情）")
            else:
                fit = "no"
                bits.append("显存不够")
            out.append({
                "id": f.name,
                "path": str(f),
                "dir": str(f.parent),
                "size_gb": gb,
                "mmproj": str(mmproj) if mmproj else "",
                "mmproj_gb": mm_gb,
                "draft": str(draft) if draft else "",
                "draft_gb": dr_gb,
                "vision": vision,
                "vram_need_gb": need,
                "ok": fit == "co",
                "fit": fit,
                "hint": "，".join(bits),
                "role": role,
                "role_note": role_note,
                "basis": basis,
            })
    order = {"co": 0, "solo": 1, "no": 2}
    out.sort(key=lambda x: (order.get(x.get("fit"), 3),
                            "翻译" in x.get("role", ""),
                            x["size_gb"]))
    return out


# ---------------------------------------------------------------- 其它模型


def _dirs(parent: Path) -> list[str]:
    try:
        return sorted(p.name for p in parent.iterdir() if p.is_dir())
    except Exception:
        return []


def list_face_models() -> list[dict]:
    base = ROOT / "CV" / "models" / "insightface" / "models"
    return [{"id": n, "hint": "快（ResNet50）" if n == "buffalo_l" else "准但慢 2-3 倍"}
            for n in _dirs(base)]


_ASR_HINTS = [
    ("x-asr", "流式 · 中英混说 · 带标点 · 480ms 块（推荐）"),
    ("streaming-paraformer", "流式 · 中英混说 · 无标点"),
    ("whisper", "整段 · 多语种自动判语言· 说完停顿约 0.5 秒才出字，比流式慢约 2 秒"),
    ("paraformer-zh", "离线（整段识别）· 中文 · 不是流式模型，选了会退回默认引擎"),
    ("nemotron-160ms", "流式 · 160ms 块 · **仅英文**（NVIDIA nemotron-en-0.6b）"),
    ("nemotron-560ms", "流式 · 560ms 块 · **仅英文**（NVIDIA nemotron-en-0.6b）"),
    ("nemotron-3.5-560ms", "流式 · 560ms · 来历未标注（文件与 nemotron 同构，中文未验证）"),
    ("sensevoice", "离线 · 中文 · 带情绪识别（SER 就用它）"),
]


def _asr_registry_names() -> set:
    """ASR 注册表里到底登记了哪些模型（登记过才代表引擎能加载）。"""
    mod = _load_asr_config_module()
    if mod is None:
        return set()
    try:
        return set((getattr(mod, "MODEL_REGISTRY", None) or {}).keys())
    except Exception:
        return set()


def list_asr_models() -> list[dict]:
    base = ROOT / "ASR" / "models"
    reg = _asr_registry_names()
    out = []
    for name in _dirs(base):
        if name.startswith(("model_", "sensevoice", "vad")):
            continue
        d = base / name
        # 只列"真能拿来识别"的目录：注册表里有它，或者目录里有 tokens.txt。
        # ASR/models/vad（只有 silero_vad.onnx）这种辅助目录绝不能混进识别模型下拉——
        # 2026-12-04 有人选到过它，主链路 ASR 直接不可用，界面还看不出来。
        if reg and name not in reg and not (d / "tokens.txt").is_file():
            continue
        hint = ""
        for k, v in _ASR_HINTS:
            if k in name:
                hint = v
                break
        size = 0.0
        try:
            size = round(sum(p.stat().st_size for p in d.rglob("*")
                             if p.is_file()) / 1024 ** 3, 1)
        except Exception:
            pass
        out.append({"id": name, "hint": hint, "size_gb": size,
                    "langs": sorted(langs_of_model(name))})
    return out


def list_ser_models() -> list[dict]:
    base = ROOT / "ASR" / "models"
    return [{"id": n, "hint": "离线 · 中文情绪"} for n in _dirs(base) if "sensevoice" in n]


def list_speaker_models() -> list[dict]:
    base = ROOT / "ASR" / "models" / "model_speaker"
    try:
        return [{"id": p.name, "hint": "声纹" if "campplus" in p.name else "声纹（备用）"}
                for p in sorted(base.glob("*.onnx"))]
    except Exception:
        return []


# ---------------------------------------------------------------- 离线识别

_OFFLINE_ASR_META = {
    "qwen": ("Qwen3-ASR-1.7B（离线 · 30 语种）",
             "最准、带标点；纯 CPU，比实时慢一倍（RTF≈1.9）"),
    "whisper": ("Whisper-small（离线 · 多语种）",
                "快（RTF≈0.5），多语种；中文不如 Qwen 准"),
}


def _offline_asr_probe(kind: str) -> tuple[bool, float, str]:
    """返回 (模型是否就绪, 体积 GB, 不就绪时给人看的一句话)。"""
    if kind == "qwen":
        files = list(QWEN_ASR_DIR.glob("*.gguf")) if QWEN_ASR_DIR.is_dir() else []
        if not files:
            return False, 0.0, "找不到 Qwen3-ASR 的 GGUF（Documents\\llamacpp 下）"
        size = round(sum(f.stat().st_size for f in files) / 1024 ** 3, 1)
        has_mmproj = any("mmproj" in f.name.lower() for f in files)
        return has_mmproj, size, ("" if has_mmproj else "缺投影器 mmproj-*.gguf")
    if kind == "whisper":
        need = ["small-encoder.int8.onnx", "small-decoder.int8.onnx",
                "small-tokens.txt"]
        if not all((WHISPER_ASR_DIR / f).is_file() for f in need):
            return False, 0.0, "ASR\\models 下缺 Whisper-small 的三个文件"
        size = round(sum((WHISPER_ASR_DIR / f).stat().st_size for f in need)
                     / 1024 ** 3, 1)
        return True, size, ""
    return False, 0.0, "未知引擎"


def default_offline_engine() -> str:
    """没指定时的自动选择：有 Qwen 用 Qwen，否则 Whisper，都没有返回空。"""
    for kind in ("qwen", "whisper"):
        ok, _size, _why = _offline_asr_probe(kind)
        if ok:
            return kind
    return ""


def norm_offline_engine(v) -> str:
    v = str(v or "").strip().lower()
    return v if v in ("auto", "qwen", "whisper", "none") else "auto"


def list_offline_asr_models() -> list[dict]:
    """「离线识别」下拉的选项；ready=False 的也能选，提示里会讲清风险。"""
    auto = default_offline_engine()
    auto_name = _OFFLINE_ASR_META.get(auto, ("（没找到可用模型）", ""))[0]
    out = [{
        "id": "auto",
        "name": f"自动（现在会用 {auto_name}）",
        "hint": "按「Qwen → Whisper」挑第一个模型齐全的",
        "size_gb": 0.0,
        "ready": bool(auto),
    }]
    for kind in ("qwen", "whisper"):
        ok, size, why = _offline_asr_probe(kind)
        name, desc = _OFFLINE_ASR_META[kind]
        out.append({
            "id": kind,
            "name": name,
            "hint": desc if ok else f"{desc}；**{why}**，现在选它会报错",
            "size_gb": size,
            "ready": ok,
        })
    out.append({
        "id": "none",
        "name": "不用（只留流式识别）",
        "hint": "不启用离线识别；单独调用时仍用 Whisper 兜底（最快）",
        "size_gb": 0.0,
        "ready": True,
    })
    return out


def _voice_pitch() -> dict:
    """读实测音高表（data/tts_data/voice_pitch.json），没有就返回空。"""
    try:
        import json as _json
        p = ROOT / "data" / "tts_data" / "voice_pitch.json"
        if p.is_file():
            data = _json.loads(p.read_text(encoding="utf-8"))
            return {k: float(v.get("f0", 0) or 0) for k, v in data.items()}
    except Exception:
        pass
    return {}


def list_tts_voices() -> list[dict]:
    """从 MOSS 运行时源码扫预置音色（实际 15 个）。"""
    try:
        text = TTS_RUNTIME.read_text(encoding="utf-8", errors="replace")
        block = re.search(r"_DEFAULT_VOICE_FILES[^{]*\{(.*?)\}", text, re.S)
        if block:
            pairs = re.findall(r'"([A-Za-z]+)"\s*:\s*\(\s*"[^"]*"\s*,\s*"([^"]+)"\s*\)',
                               block.group(1))
            if pairs:
                zh = {"Chinese male voice A": "中文男声 A", "Chinese male voice B": "中文男声 B",
                      "Chinese male voice C": "中文男声 C", "Chinese female voice A": "中文女声 A",
                      "Chinese female voice B": "中文女声 B", "Chinese female voice C": "中文女声 C",
                      "Trump reference voice": "英文男声（Trump 参考音）",
                      "English female voice A": "英文女声 A", "English female voice B": "英文女声 B",
                      "English male voice A": "英文男声 A", "English male voice B": "英文男声 B",
                      "Japanese female voice A": "日文女声 A", "Japanese female voice B": "日文女声 B",
                      "Japanese female voice C": "日文女声 C", "Japanese female voice D": "日文女声 D",
                      "Japanese female voice E": "日文女声 E"}
                pitch = _voice_pitch()
                out = []
                for n, d in pairs:
                    label = zh.get(d, d)
                    f0 = pitch.get(n, 0)
                    if f0:
                        label += f" · 实测≈{f0:.0f}Hz"
                        want_female = "female" in d.lower()
                        if want_female and f0 < 165:
                            label += "（偏低，听着偏中性/男声）"
                        elif (not want_female) and f0 >= 165 and "male" in d.lower():
                            label += "（偏高）"
                    if n == "Yuewen":
                        label += "（推荐·默认）"
                    out.append({"id": n, "name": f"{n} · {label}", "hint": label,
                                "lang": d.split()[0], "f0": f0})
                return out
    except Exception:
        pass
    # 扫不到运行时清单时的兜底：这三项标 ready=False，界面上会显示「（缺件）」——
    # 与其让人以为 MOSS 有音色可选、结果一句都合成不了，不如当场标出来。
    _why = "（没扫到 MOSS 运行时清单，这项只是兜底）"
    return [{"id": "Xiaoyu", "name": "Xiaoyu · 中文女声 A",
             "hint": "Chinese female voice A" + _why, "ready": False},
            {"id": "Yuewen", "name": "Yuewen · 中文女声 B（推荐·默认）",
             "hint": "Chinese female voice B" + _why, "ready": False},
            {"id": "Lingyu", "name": "Lingyu · 中文女声 C",
             "hint": "Chinese female voice C" + _why, "ready": False}]


# ---------------------------------------------------------------- 当前状态


def _yaml(p: Path) -> dict:
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def current_state() -> dict:
    launcher = load_launcher()
    active = _read_json(ACTIVE_JSON, {}).get("active", {})
    cv = _yaml(CV_YAML)
    asr = _yaml(ASR_YAML)
    face = (active.get("CV.face") or {}).get("name") or "buffalo_l"
    affect_cfg = cv.get("affect") or {}
    llm_cfg = launcher.get("llm", {})
    chosen = llm_cfg.get("model_path") or llm_cfg.get("model") or ""
    return {
        "launcher": launcher,
        "models": {
            "face": face,
            "asr": (active.get("ASR.stream_asr") or {}).get("name", ""),
            "ser": (active.get("ASR.audio_ser") or {}).get("name", ""),
            "speaker": (active.get("ASR.speaker") or {}).get("name", ""),
            "llm": chosen,
            # 离线识别（只给单独调用用）：auto / qwen / whisper / none
            "offline_asr": norm_offline_engine(
                (launcher.get("asr") or {}).get("offline_engine", "auto")),
        },
        "toggles": {
            "affect": bool(affect_cfg.get("enable", True)),
            "affect_device": affect_cfg.get("device", "cpu"),
            "affect_profile": affect_cfg.get("interval_profile", "低"),
            "custom_interval_sec": float(affect_cfg.get("custom_interval_sec", 3.0)),
            "yolo": bool((cv.get("yolo") or {}).get("enable", False)),
            "ser": bool((asr.get("ser") or {}).get("enable", True)),
            "speaker": bool((asr.get("speaker") or {}).get("enable", True)),
            "merge_profile": asr.get("merge_profile", "中"),
            "lang": launcher.get("lang", "zh"),
        },
        "options": {
            "llm": list_llm_models(),
            "face": list_face_models(),
            "asr": list_asr_models(),
            "ser": list_ser_models(),
            "speaker": list_speaker_models(),
            "tts": list_tts_voices(),
            "offline_asr": list_offline_asr_models(),
        },
        "hw": {"vram_total_gb": VRAM_TOTAL_GB,
               "vram_budget_gb": round(VRAM_TOTAL_GB - VRAM_RESERVE_GB, 2)},
    }


# ---------------------------------------------------------------- 保存


def _backup_configs() -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = ROOT / ".dsh-dev" / f"backup-launcher-{stamp}"
    dst.mkdir(parents=True, exist_ok=True)
    for p in (ACTIVE_JSON, CV_YAML, ASR_YAML, LAUNCHER_JSON):
        if p.exists():
            shutil.copy2(p, dst / p.name)
    return dst


def _patch_yaml(path: Path, changes: dict) -> None:
    data = _yaml(path)
    for section, kv in changes.items():
        if isinstance(kv, dict):
            data.setdefault(section, {})
            if isinstance(data[section], dict):
                data[section].update(kv)
        else:
            data[section] = kv
    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    out = yaml.safe_dump(data, allow_unicode=True, sort_keys=False,
                         default_flow_style=False)
    if crlf:
        out = out.replace("\n", "\r\n")
    path.write_text(out, encoding="utf-8", newline="")


def _resolve_tts_engine(payload: dict) -> str:
    """这次保存该用哪个语音引擎（moss / gsv / api）。

    2026-12-04：`save_all` 原来压根不写 `tts.engine`，页面选了 MOSS 也存不进去，
    配置里一直是旧引擎 —— 用户看到的就是"我开了 MOSS 却没声音"。
    规则：页面带了合法值就用它；没带（旧页面只改音色）保留磁盘现状；都没有就 moss。
    """
    try:
        known = list((load_tts_registry().get("engines") or {}).keys())
    except Exception:
        known = []
    want = str((payload.get("tts") or {}).get("engine") or "").strip()
    if want and want in known:
        return want
    try:
        cur = str((load_launcher().get("tts") or {}).get("engine") or "").strip()
        if cur and cur in known:
            return cur
    except Exception:
        pass
    return "moss" if (not known or "moss" in known) else known[0]


def save_all(payload: dict) -> dict:
    _backup_configs()
    llm_in = payload.get("llm") or {}
    model_path = str(llm_in.get("model_path") or "").strip()
    mmproj_path = str(llm_in.get("mmproj_path") or "").strip()
    draft_path = str(llm_in.get("draft_path") or "").strip()
    vision_mode = str(llm_in.get("vision_mode") or "auto").strip().lower()
    if vision_mode not in ("auto", "on", "off"):
        vision_mode = "auto"
    model_name = Path(model_path).name if model_path else str(llm_in.get("model") or "")

    # 模型来源（外部 API）
    backend = str(llm_in.get("backend") or "local").strip().lower()
    if backend not in ("local", "openai"):
        backend = "local"
    api_base = str(llm_in.get("api_base") or "").strip().rstrip("/")
    api_model = str(llm_in.get("api_model") or "").strip()
    api_key_in = str(llm_in.get("api_key") or "").strip()
    _old_key = str((load_launcher().get("llm") or {}).get("api_key") or "")
    # 留空或填的是打码占位 → 保留原密钥（避免每次保存都把密钥清掉）
    if not api_key_in or api_key_in.startswith("sk-…") or set(api_key_in) == {"*"}:
        api_key = _old_key
    else:
        api_key = api_key_in
    if backend == "openai":
        if not api_base:
            raise ValueError("外部 API 模式需要填接口地址（例如 https://api.deepseek.com）")
        if not api_model:
            raise ValueError("外部 API 模式需要填模型名（例如 deepseek-chat）")

    launcher = save_launcher({
        "services": payload.get("services", {}),
        "llm": {
            "model": model_name,
            "model_path": model_path,
            "mmproj_path": mmproj_path,
            "draft_path": draft_path,
            "vision_mode": vision_mode,
            "ngl": int(llm_in.get("ngl") or 99),
            "ctx": int(llm_in.get("ctx") or 4096),
            "fa": bool(llm_in.get("fa", True)),
            "reasoning_budget": int(llm_in.get("reasoning_budget", 0)),
            # 多轮上下文：轮数 0–50（0=不保留），存活时间 0–7200 秒
            "context_turns": max(0, min(50, int(llm_in.get("context_turns", 10) or 0))),
            "context_ttl_sec": max(0.0, min(7200.0,
                                            float(llm_in.get("context_ttl_sec", 300) or 0))),
            "backend": backend,
            "api_base": api_base,
            "api_key": api_key,
            "api_model": api_model,
        },
        "model_dirs": payload.get("model_dirs") or [],
        "cv": {"affect": bool((payload.get("cv") or {}).get("affect", True)),
               "yolo": bool((payload.get("cv") or {}).get("yolo", False))},
        "asr": {"ser": bool((payload.get("asr") or {}).get("ser", True)),
                "speaker": bool((payload.get("asr") or {}).get("speaker", True)),
                # 离线识别（单独调用用）：auto / qwen / whisper / none
                "offline_engine": norm_offline_engine(
                    (payload.get("asr") or {}).get("offline_engine"))},
        "tts": {
            "voice": str((payload.get("tts") or {}).get("voice") or "Yuewen"),
            "speak": bool((payload.get("tts") or {}).get("speak", True)),
            # 发声设备：留空 = 自动挑真实声卡（跳过 Steam 虚拟设备）
            "output_device": str((payload.get("tts") or {}).get("output_device") or "").strip(),
            # 2026-12-04：引擎原来根本没写进去 —— 页面选了 MOSS 也白选，
            # 配置里一直是旧引擎（gsv），于是"开了 MOSS 却没声音"。
            "engine": _resolve_tts_engine(payload),
        },
        "start_order": payload.get("start_order") or "vision",
        "lang": payload.get("lang") or "zh",
        "preset": payload.get("preset", ""),
    })

    cvp = payload.get("cv") or {}
    cv_changes = {"affect": {"enable": bool(cvp.get("affect", True))},
                  "yolo": {"enable": bool(cvp.get("yolo", False))}}
    if cvp.get("affect_profile"):
        cv_changes["affect"]["interval_profile"] = cvp["affect_profile"]
    if cvp.get("custom_interval_sec") is not None:
        cv_changes["affect"]["custom_interval_sec"] = float(cvp["custom_interval_sec"])
    _patch_yaml(CV_YAML, cv_changes)

    asrp = payload.get("asr") or {}
    asr_changes = {"ser": {"enable": bool(asrp.get("ser", True))},
                   "speaker": {"enable": bool(asrp.get("speaker", True))}}
    if asrp.get("merge_profile"):
        asr_changes["merge_profile"] = asrp["merge_profile"]
    _patch_yaml(ASR_YAML, asr_changes)

    models = payload.get("models") or {}
    if models:
        data = _read_json(ACTIVE_JSON, {"version": "1.0", "active": {}})
        act = data.setdefault("active", {})
        if models.get("face"):
            act["CV.face"] = {"name": models["face"], "module": "CV",
                              "type": "face_recognition",
                              "rel_path": f"CV/models/insightface/models/{models['face']}"}
        if models.get("asr"):
            act["ASR.stream_asr"] = {"name": models["asr"], "module": "ASR",
                                     "type": "asr_other",
                                     "rel_path": f"ASR/models/{models['asr']}"}
        if models.get("ser"):
            act["ASR.audio_ser"] = {"name": models["ser"], "module": "ASR",
                                    "type": "offline_asr_ser",
                                    "rel_path": f"ASR/models/{models['ser']}"}
        if models.get("speaker"):
            act["ASR.speaker"] = {"name": models["speaker"], "module": "ASR",
                                  "type": "speaker",
                                  "rel_path": f"ASR/models/model_speaker/{models['speaker']}"}
        data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _write_json(ACTIVE_JSON, data)

    return {"ok": True, "launcher": launcher, "state": current_state()}


# ---------------------------------------------------------------- 预设


def apply_preset(name: str) -> dict:
    presets = {
        "省显存": {
            "services": {"cv": True, "asr": True, "llm": True, "tts": False},
            "llm": {"model": "minicpm5-1b-f16.gguf", "model_path": "", "mmproj_path": "",
                    "ngl": 99, "ctx": 2048, "fa": True, "reasoning_budget": 0},
            "cv": {"affect": True, "affect_device": "cpu", "affect_profile": "低", "yolo": False},
            "asr": {"ser": False, "speaker": True, "merge_profile": "中"},
        },
        "平衡": {
            "services": {"cv": True, "asr": True, "llm": True, "tts": False},
            "llm": {"model": "minicpm5-1b-f16.gguf", "model_path": "", "mmproj_path": "",
                    "ngl": 99, "ctx": 4096, "fa": True, "reasoning_budget": 0},
            "cv": {"affect": True, "affect_device": "cpu", "affect_profile": "低", "yolo": False},
            "asr": {"ser": True, "speaker": True, "merge_profile": "中"},
        },
        "质量优先": {
            "services": {"cv": True, "asr": True, "llm": True, "tts": True},
            "llm": {"model": "MiniCPM5-2B-Q8_0.gguf", "model_path": "", "mmproj_path": "",
                    "ngl": 99, "ctx": 4096, "fa": True, "reasoning_budget": 0},
            "cv": {"affect": True, "affect_device": "cpu", "affect_profile": "中", "yolo": False},
            "asr": {"ser": True, "speaker": True, "merge_profile": "中"},
        },
        "视觉": {
            "services": {"cv": False, "asr": True, "llm": True, "tts": False},
            "llm": {"model": "MiniCPM-V-4_6-F16.gguf", "model_path": "", "mmproj_path": "",
                    "draft_path": "", "ngl": 99, "ctx": 2048, "fa": True,
                    "reasoning_budget": 0},
            "cv": {"affect": False, "affect_device": "cpu", "affect_profile": "低", "yolo": False},
            "asr": {"ser": True, "speaker": True, "merge_profile": "中"},
        },
    }
    p = presets.get(name)
    if not p:
        return {"ok": False, "error": f"未知预设: {name}"}
    p = json.loads(json.dumps(p))
    p["preset"] = name
    return {"ok": True, "preset": name, "payload": p}


# ---------------------------------------------------------------- 语言表
# 语言码 → 中文名。Whisper 全家桶都在这里，其它模型按自己的能力从表里挑。
LANG_LABELS: dict[str, str] = {
    "auto": "自动识别",
    "zh": "中文", "en": "英语", "yue": "粤语", "ja": "日语", "ko": "韩语",
    "fr": "法语", "de": "德语", "es": "西班牙语", "it": "意大利语",
    "pt": "葡萄牙语", "ru": "俄语", "ar": "阿拉伯语", "nl": "荷兰语",
    "pl": "波兰语", "tr": "土耳其语", "sv": "瑞典语", "da": "丹麦语",
    "no": "挪威语", "fi": "芬兰语", "cs": "捷克语", "sk": "斯洛伐克语",
    "hu": "匈牙利语", "ro": "罗马尼亚语", "bg": "保加利亚语",
    "hr": "克罗地亚语", "sr": "塞尔维亚语", "sl": "斯洛文尼亚语",
    "uk": "乌克兰语", "be": "白俄罗斯语", "el": "希腊语", "he": "希伯来语",
    "fa": "波斯语", "ur": "乌尔都语", "hi": "印地语", "bn": "孟加拉语",
    "ta": "泰米尔语", "te": "泰卢固语", "mr": "马拉地语",
    "gu": "古吉拉特语", "kn": "卡纳达语", "ml": "马拉雅拉姆语",
    "pa": "旁遮普语", "ne": "尼泊尔语", "si": "僧伽罗语", "th": "泰语",
    "vi": "越南语", "id": "印尼语", "ms": "马来语", "tl": "菲律宾语",
    "my": "缅甸语", "km": "高棉语", "lo": "老挝语", "ka": "格鲁吉亚语",
    "hy": "亚美尼亚语", "az": "阿塞拜疆语", "kk": "哈萨克语",
    "ky": "吉尔吉斯语", "uz": "乌兹别克语", "tg": "塔吉克语",
    "mn": "蒙古语", "bo": "藏语", "sw": "斯瓦希里语", "am": "阿姆哈拉语",
    "so": "索马里语", "yo": "约鲁巴语", "ig": "伊博语", "ha": "豪萨语",
    "zu": "祖鲁语", "af": "南非荷兰语", "ca": "加泰罗尼亚语",
    "gl": "加利西亚语", "eu": "巴斯克语", "cy": "威尔士语",
    "ga": "爱尔兰语", "gd": "苏格兰盖尔语", "is": "冰岛语",
    "lv": "拉脱维亚语", "lt": "立陶宛语", "et": "爱沙尼亚语",
    "mt": "马耳他语", "sq": "阿尔巴尼亚语", "mk": "马其顿语",
    "bs": "波斯尼亚语", "lb": "卢森堡语", "fo": "法罗语", "la": "拉丁语",
    "haw": "夏威夷语", "mi": "毛利语", "oc": "奥克语", "br": "布列塔尼语",
    "tt": "鞑靼语", "ba": "巴什基尔语", "su": "巽他语", "jv": "爪哇语",
    "yi": "意第绪语", "ps": "普什图语", "sd": "信德语", "as": "阿萨姆语",
    "sa": "梵语", "ln": "林加拉语", "sn": "绍纳语",
}

# Whisper 官方支持 99 种语言，整表都能选
WHISPER_ALL = [c for c in LANG_LABELS if c != "auto"]


def _load_asr_config_module():
    """只加载 ASR/stream/config.py 这个文件本身（绕过包 __init__，不碰 sherpa）。"""
    import importlib.util
    path = ROOT / "ASR" / "stream" / "config.py"
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("_asr_cfg_probe", str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


_LANGS_CACHE: dict[str, set] = {}


def langs_of_model(model_name: str) -> set:
    """某个识别模型能认哪些语言（自动从 ASR 的注册表读，读不到就按名字猜）。"""
    if model_name in _LANGS_CACHE:
        return _LANGS_CACHE[model_name]

    name = (model_name or "").lower()
    langs: set = set()

    if "whisper" in name:
        langs = {"auto", *WHISPER_ALL}
    else:
        mod = _load_asr_config_module()
        if mod is not None:
            try:
                registry = getattr(mod, "MODEL_REGISTRY", None) or {}
                spec = registry.get(model_name) or {}
                langs = set(spec.get("langs") or ())
            except Exception:
                langs = set()
        if not langs:
            # 兜底：按名字给个保守估计
            if "nemotron" in name:
                langs = {"auto", "en", "zh", "ja", "ko", "yue"}
            elif "sensevoice" in name:
                langs = {"auto", "zh", "en", "ja", "ko", "yue"}
            elif "paraformer" in name or "x-asr" in name:
                langs = {"auto", "zh", "en"}
            else:
                langs = {"auto"}
        langs.add("auto")

    _LANGS_CACHE[model_name] = langs
    return langs


def list_langs() -> list[dict]:
    """界面用：语言码 + 中文名，按名字排序（自动识别排最前）。"""
    out = [{"id": "auto", "name": LANG_LABELS["auto"]}]
    for code in sorted(WHISPER_ALL, key=lambda c: LANG_LABELS.get(c, c)):
        out.append({"id": code, "name": LANG_LABELS.get(code, code)})
    return out


# ---------------------------------------------------------------- TTS 引擎
TTS_REGISTRY_PATH = ROOT / "config" / "tts_voices.json"


def load_tts_registry() -> dict:
    try:
        if TTS_REGISTRY_PATH.is_file():
            return json.loads(TTS_REGISTRY_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


_TTS_ENGINE_ORDER = ("moss", "gsv", "api", "larynx")


def _larynx_ready(eng: dict) -> tuple[bool, str]:
    """rustlarynx 能不能用：worker 脚本与 larynx.exe 都得在（缺一个就整项不显示）。

    它没有模型权重（纯 DSP），所以"能用"的判据只有这两件文件。
    """
    worker = Path(str(eng.get("worker") or ""))
    if not worker.is_file():
        return False, f"找不到 worker 脚本 {worker}"
    root = Path(str(eng.get("tts_root") or ""))
    for c in (root / "target" / "release" / "larynx.exe", root / "larynx.exe"):
        if c.is_file():
            return True, ""
    return False, f"找不到 larynx.exe（应在 {root}\\target\\release\\larynx.exe）"


def _deepseek_tts_ready() -> tuple[bool, str]:
    """DeepSeek 的 TTS 能不能用：要有 API Key，而且接口地址确实是 DeepSeek。

    没配就**不把这个引擎显示出来**（不是置灰）——留着会干扰判断。
    """
    try:
        d = json.loads((ROOT / "config" / "launcher.json").read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"读不到 config/launcher.json（{type(e).__name__}）"
    llm = d.get("llm") or {}
    key = str(llm.get("api_key") or "").strip()
    base = str(llm.get("api_base") or "").strip()
    if not key:
        return False, "还没配 API Key"
    if base and "deepseek" not in base.lower():
        return False, f"现在的模型接口不是 DeepSeek（{base}）"
    return True, ""


def _engine_default_voice(key: str, reg: dict) -> str:
    """每个引擎的默认音色：清单里写死的优先，没写就取第一个能用的。"""
    eng = (reg.get("engines") or {}).get(key) or {}
    v = str(eng.get("voice") or "").strip()
    if v:
        return v
    voices = reg.get("voices") or {}
    for k, item in voices.items():
        if (item.get("engine") or "gsv") == key and item.get("ready"):
            return k
    return ""


def list_tts_engines() -> list[dict]:
    """播报引擎（MOSS / GPT-SoVITS / DeepSeek API / rustlarynx 实验档）。

    用不了的引擎直接不返回（例如没配 DeepSeek 的 Key 就没有 API 这一项，
    没编译出 larynx.exe 就没有 rustlarynx 这一项）。
    """
    reg = load_tts_registry()
    engines = reg.get("engines") or {}
    out = []
    for key in _TTS_ENGINE_ORDER:
        eng = engines.get(key)
        if not eng:
            continue
        if key == "api":
            ready, why = _deepseek_tts_ready()
            if not ready:
                continue
        if key == "larynx":
            ready, why = _larynx_ready(eng)
            if not ready:
                continue
        out.append({"id": key,
                    "name": eng.get("label") or key,
                    "hint": eng.get("note") or "",
                    "mode_hint": eng.get("mode_hint") or "",
                    "voice": _engine_default_voice(key, reg)})
    if not out:
        # 注册表读不出来时的最后兜底（页面靠 mode_hint 显示说明，缺了会显示成 undefined）
        out = [{"id": "moss", "name": "MOSS（CPU，不占显存）", "hint": "",
                "mode_hint": "TTS 在独立环境里跑，纯 CPU，不占显存。",
                "voice": "Yuewen"}]
    return out


def list_engine_voices(engine: str = "gsv") -> list[dict]:
    """某个引擎的音色清单（缺零件的也列出来，标 ready=false）。

    MOSS 的音色不在注册表里（是从运行时源码扫出来的），但对外同样走这个函数，
    调用方不必再判断"这是哪个引擎"——那种判断迟早会和注册表打架。
    """
    if engine == "moss":
        # 字段要和其它引擎对齐：engine 标明归属、ready 标明能不能用。
        # MOSS 的音色是随包预置的（list_tts_voices 从运行时源码里扫出文件名），
        # 扫到了就说明包在，所以这里默认 ready=True；扫不到时那边会自己给 False。
        out = []
        for x in list_tts_voices():
            y = dict(x)
            y["engine"] = "moss"
            y.setdefault("ready", True)
            out.append(y)
        return out
    reg = load_tts_registry()
    out = []
    for key, v in (reg.get("voices") or {}).items():
        if (v.get("engine") or "gsv") != engine:
            continue
        out.append({
            "id": key,
            "name": v.get("label") or key,
            "hint": v.get("note") or "",
            "ready": bool(v.get("ready")),
            "engine": engine,
        })
    out.sort(key=lambda x: (not x["ready"], x["name"]))
    return out


def list_gsv_voices() -> list[dict]:
    """GPT-SoVITS 的音色（兼容旧接口）。"""
    return list_engine_voices("gsv")


def default_tts_engine() -> str:
    reg = load_tts_registry()
    return str(reg.get("default_engine") or "moss")


def default_tts_voice(engine: str) -> str:
    reg = load_tts_registry()
    v = _engine_default_voice(engine, reg)
    if v:
        return v
    return str(reg.get("default_voice") or "Yuewen")


# ---------------------------------------------------------------- 识别语言
ASR_YAML_PATH = ROOT / "config" / "asr.yaml"


def current_asr_language() -> str:
    """读 config/asr.yaml 里现在生效的识别语言（ASR 服务就是读这个文件）。"""
    try:
        import yaml
        if ASR_YAML_PATH.is_file():
            raw = yaml.safe_load(ASR_YAML_PATH.read_text(encoding="utf-8")) or {}
            return str(raw.get("language") or "auto")
    except Exception:
        pass
    return "auto"


def save_asr_language(lang: str) -> bool:
    """把选定的识别语言写回 config/asr.yaml（其它键原样保留）。"""
    lang = (lang or "").strip()
    if not lang:
        return False
    try:
        import yaml
        raw = {}
        if ASR_YAML_PATH.is_file():
            raw = yaml.safe_load(ASR_YAML_PATH.read_text(encoding="utf-8")) or {}
        raw["language"] = lang
        ASR_YAML_PATH.write_text(
            yaml.safe_dump(raw, allow_unicode=True, sort_keys=False),
            encoding="utf-8")
        return True
    except Exception:
        return False
