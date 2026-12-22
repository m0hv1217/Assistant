"""Stream ASR 配置（自动发现模型 + 静态注册表 + 工作模型覆盖）"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


ASR_ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ASR_ROOT / "models"

# 统一目录约定（2026-10-22 起）：config/ 放配置，data/ 放数据
ASSISTANT_ROOT = ASR_ROOT.parent
CONFIG_DIR = ASSISTANT_ROOT / "config"
DATA_DIR = ASSISTANT_ROOT / "data"
ASR_DATA_DIR = DATA_DIR / "asr_data"

# 工作模型表路径（由 model_manager.py 维护，在 Assistant/config/ 下）
ACTIVE_MODELS_PATH = CONFIG_DIR / "active_models.json"


# ============================================================
# 语言代码
# ============================================================

NEMOTRON_LANG_INDEX = {
    "auto": None,
    "en":   1,
    "zh":   2,
    "ja":   3,
    "ko":   4,
    "yue":  5,
}

# 各类型模型默认支持的语言
NEMOTRON_LANGS   = {"auto", "en", "zh", "ja", "ko", "yue"}
PARAFORMER_LANGS = {"auto", "zh", "en"}
SENSEVOICE_LANGS = {"auto", "zh", "en", "ja", "ko", "yue"}
ENGLISH_ONLY     = {"auto", "en"}

# Whisper 整段模式能认的语种（它本身支持 99 种，这里列常用的）
WHISPER_LANGS = {
    "auto", "zh", "en", "it", "es", "fr", "de", "pt", "ru",
    "ja", "ko", "yue", "ar", "nl", "pl", "tr", "sv", "el",
}

# 允许通过 asr.yaml / /start 传进来的语言码（多语种模型要用）
SUPPORTED_LANGS = {
    "auto", "en", "zh", "ja", "ko", "yue",
    "it", "es", "fr", "de", "pt", "ru", "ar", "nl", "pl", "tr",
    "sv", "el",
}


# ============================================================
# 静态注册表（用户手动配置，可提供别名 + 覆盖自动发现）
# ============================================================
#
# 说明：
#   - 这里的 key 是"别名"，用户可以写一个短名字指向某个目录
#   - dir 必须对应 models/ 下的实际目录名
#   - 自动发现会自动补充未列出的模型（key = 目录名）
#   - 如果自动发现的目录名和这里冲突，静态注册表优先

STATIC_MODEL_REGISTRY: dict[str, dict] = {
    # ---- 别名（短名字，指向自动发现的目录）----
    "paraformer-streaming-zh-en": {
        "type": "paraformer",
        "dir": "sherpa-onnx-streaming-paraformer-bilingual-zh-en",
        "desc": "Paraformer 流式（中英双语，中文精度高）",
        "langs": PARAFORMER_LANGS,
        "files": {
            "encoder": "encoder.int8.onnx",
            "decoder": "decoder.int8.onnx",
            "tokens":  "tokens.txt",
        },
        "streaming": True,
    },
    "sensevoice": {
        "type": "sense_voice",
        "dir": "sensevoice",
        "desc": "SenseVoice（中/英/日/韩/粤，ASR + 情感 + 事件）",
        "langs": SENSEVOICE_LANGS,
        "files": {
            "model":  "model.int8.onnx",
            "tokens": "tokens.txt",
        },
        "streaming": False,
    },
    "nemotron-3.5-560ms": {
        "type": "transducer",
        "dir": "nemotron-3.5-560ms",
        "desc": "Nemotron 3.5 多语言流式（560ms，40+ 语言）",
        "langs": NEMOTRON_LANGS,
        "files": {
            "encoder": "encoder.int8.onnx",
            "decoder": "decoder.int8.onnx",
            "joiner":  "joiner.int8.onnx",
            "tokens":  "tokens.txt",
        },
        "streaming": True,
    },
    # 注意：nemotron-3.5-320ms 暂未下载（目录为空），等下载后再启用

    # ---- Whisper 整段模式（说完一段再识别，语言自动判）----
    # sherpa-onnx 1.13.8 没有「流式 Whisper」接口，所以它只能走整段这条路：
    # 会话检测到你停顿 0.5 秒，才把这一段送去识别（engine.SILENCE_FLUSH_TYPES）。
    "sherpa-onnx-whisper-small": {
        "type": "generic_offline",
        "dir": "sherpa-onnx-whisper-small",
        "desc": "Whisper-small 整段（多语种·自动判语言·含意大利语）",
        "langs": WHISPER_LANGS,
        "files": {
            "encoder": "small-encoder.int8.onnx",
            "decoder": "small-decoder.int8.onnx",
            "tokens":  "small-tokens.txt",
        },
        "streaming": False,
    },
    # 友好别名（和上面同一个目录）
    "whisper-small": {
        "type": "generic_offline",
        "dir": "sherpa-onnx-whisper-small",
        "desc": "Whisper-small 整段（多语种·自动判语言·含意大利语）",
        "langs": WHISPER_LANGS,
        "files": {
            "encoder": "small-encoder.int8.onnx",
            "decoder": "small-decoder.int8.onnx",
            "tokens":  "small-tokens.txt",
        },
        "streaming": False,
    },
}


# ============================================================
# 自动发现
# ============================================================

def _detect_transducer_langs(name_lower: str) -> set:
    """
    推断 transducer 模型支持的语言。

    规则：
        - 名字含 "3.5" 或 "multilingual" → 多语言版（40+ 语言）
        - 名字含 "nemotron" 但不含 "3.5" → 英文专用版
        - 其他 → 默认多语言
    """
    if "3.5" in name_lower or "3_5" in name_lower or "multilingual" in name_lower:
        return NEMOTRON_LANGS
    if "nemotron" in name_lower:
        return ENGLISH_ONLY
    return NEMOTRON_LANGS


def _detect_model_type(model_dir: Path) -> Optional[dict]:
    """
    根据目录内的文件结构推断模型类型。

    宽容匹配：
        - encoder / decoder / joiner / model 支持 .onnx 或 .int8.onnx 后缀
        - encoder + decoder + joiner → transducer（流式）
        - encoder + decoder（无 joiner）→ paraformer（流式）
        - 仅 model.*.onnx → 离线模型
        - 必须同时有 tokens.txt
    """
    if not model_dir.is_dir():
        return None

    try:
        files = {p.name for p in model_dir.iterdir() if p.is_file()}
    except OSError:
        return None

    def has(prefix: str) -> Optional[str]:
        """找以 prefix 开头、以 .onnx 结尾的文件，优先 .int8.onnx"""
        candidates = [
            f for f in files
            if f.startswith(prefix) and f.endswith(".onnx")
        ]
        if not candidates:
            return None
        # 优先 int8
        int8_candidates = [f for f in candidates if ".int8." in f]
        return (int8_candidates or candidates)[0]

    if "tokens.txt" not in files:
        return None

    encoder_file = has("encoder")
    decoder_file = has("decoder")
    joiner_file = has("joiner")
    model_file = has("model")

    name_lower = model_dir.name.lower()

    # ---------- Whisper 整段（文件名是 small-encoder / small-decoder 这种前缀）----------
    if "whisper" in name_lower:
        enc = next((f for f in files
                    if "encoder" in f and f.endswith(".onnx")), None)
        dec = next((f for f in files
                    if "decoder" in f and f.endswith(".onnx")), None)
        tok = next((f for f in files if f.endswith("tokens.txt")), None)
        if enc and dec and tok:
            return {
                "type": "generic_offline",
                "files": {"encoder": enc, "decoder": dec, "tokens": tok},
                "streaming": False,
                "langs": WHISPER_LANGS,
                "desc": f"[自动发现] Whisper 整段: {model_dir.name}",
            }

    # ---------- 流式：encoder + decoder ----------
    if encoder_file and decoder_file:
        if joiner_file:
            # transducer（X-ASR / Nemotron 等）
            return {
                "type": "transducer",
                "files": {
                    "encoder": encoder_file,
                    "decoder": decoder_file,
                    "joiner": joiner_file,
                    "tokens": "tokens.txt",
                },
                "streaming": True,
                "langs": _detect_transducer_langs(name_lower),
                "desc": f"[自动发现] transducer: {model_dir.name}",
            }
        else:
            # paraformer 流式
            return {
                "type": "paraformer",
                "files": {
                    "encoder": encoder_file,
                    "decoder": decoder_file,
                    "tokens": "tokens.txt",
                },
                "streaming": True,
                "langs": PARAFORMER_LANGS,
                "desc": f"[自动发现] paraformer: {model_dir.name}",
            }

    # ---------- 离线：只有 model.*.onnx ----------
    if model_file:
        if "sense" in name_lower:
            return {
                "type": "sense_voice",
                "files": {"model": model_file, "tokens": "tokens.txt"},
                "streaming": False,
                "langs": SENSEVOICE_LANGS,
                "desc": f"[自动发现] SenseVoice: {model_dir.name}",
            }
        if "paraformer" in name_lower:
            return {
                "type": "paraformer_offline",
                "files": {"model": model_file, "tokens": "tokens.txt"},
                "streaming": False,
                "langs": PARAFORMER_LANGS,
                "desc": f"[自动发现] Paraformer 离线: {model_dir.name}",
            }
        return {
            "type": "generic_offline",
            "files": {"model": model_file, "tokens": "tokens.txt"},
            "streaming": False,
            "langs": {"auto"},
            "desc": f"[自动发现] 未知离线: {model_dir.name}",
        }

    return None


def discover_models() -> dict[str, dict]:
    """扫描 models/ 目录，自动发现所有完整模型"""
    discovered: dict[str, dict] = {}
    if not MODELS_DIR.exists():
        return discovered

    for entry in MODELS_DIR.iterdir():
        if not entry.is_dir():
            continue
        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        info = _detect_model_type(entry)
        if info is None:
            continue
        discovered[entry.name] = {
            "type": info["type"],
            "dir": entry.name,
            "desc": info["desc"],
            "langs": info["langs"],
            "files": info["files"],
            "streaming": info["streaming"],
        }
    return discovered


def refresh_registry() -> dict[str, dict]:
    """刷新全局 MODEL_REGISTRY = 静态（优先） + 自动发现（补充）"""
    global MODEL_REGISTRY
    discovered = discover_models()
    merged: dict[str, dict] = {}
    merged.update(discovered)
    merged.update(STATIC_MODEL_REGISTRY)
    MODEL_REGISTRY = merged
    return MODEL_REGISTRY


# ---- 全局注册表（模块导入时自动填充）----
MODEL_REGISTRY: dict[str, dict] = {}
refresh_registry()


def list_models() -> list[dict]:
    """列出所有可用模型（供 API / UI 用）"""
    return [
        {
            "name": name,
            "desc": entry["desc"],
            "type": entry["type"],
            "streaming": entry.get("streaming", True),
            "langs": sorted(entry.get("langs", {"auto"})),
            "available": (MODELS_DIR / entry["dir"]).exists(),
        }
        for name, entry in MODEL_REGISTRY.items()
    ]


# ============================================================
# 工作模型读取（由 model_manager.py 维护）
# ============================================================

def _load_active_models() -> dict:
    """
    读取 active_models.json 里的 active 部分。

    结构：
        {
          "version": "1.0",
          "updated_at": "...",
          "active": {
            "ASR.stream_asr": {"name": ..., "rel_path": ..., "module": ..., "type": ...},
            "ASR.audio_ser": {...},
            "ASR.speaker": {...},
            ...
          }
        }

    失败或不存在 → 返回 {}
    """
    if not ACTIVE_MODELS_PATH.exists():
        return {}
    try:
        data = json.loads(ACTIVE_MODELS_PATH.read_text(encoding="utf-8"))
        return data.get("active", {}) or {}
    except Exception as e:
        print(f"[Config] 读取 active_models.json 失败: {e}，沿用默认")
        return {}


def _rel_to_asr_root(rel_from_project: str) -> Optional[str]:
    """
    把 active_models.json 里的 rel_path（相对 Assistant/）转成相对 ASR/ 的路径。

    例:
        "ASR/models/sensevoice"   → "models/sensevoice"
        "ASR/models/model_speaker/xxx.onnx" → "models/model_speaker/xxx.onnx"
        "CV/models/..."           → None（不匹配，忽略）
    """
    if not rel_from_project:
        return None
    p = Path(rel_from_project)
    parts = p.parts
    # 必须以 ASR 开头
    if len(parts) < 2 or parts[0] != "ASR":
        return None
    # 统一成正斜杠，便于跨平台拼接
    return str(Path(*parts[1:])).replace("\\", "/")


# ============================================================
# 子配置
# ============================================================

@dataclass
class ModelConfig:
    """ASR 模型运行时配置"""
    name: str = "paraformer-streaming-zh-en"
    type: str = ""
    dir: str = ""
    desc: str = ""
    langs: set = field(default_factory=set)
    streaming: bool = True

    encoder: str = ""
    decoder: str = ""
    joiner: str = ""
    tokens: str = ""
    model: str = ""

    def resolve(self) -> "ModelConfig":
        """从注册表解析出绝对路径（含目录/文件存在性检查）"""
        entry = MODEL_REGISTRY.get(self.name)
        if entry is None:
            suggestions = _suggest_similar(self.name, list(MODEL_REGISTRY.keys()))
            hint = f"\n你是否想用: {suggestions}" if suggestions else ""
            raise ValueError(
                f"未知的模型: {self.name}\n"
                f"可选: {list(MODEL_REGISTRY.keys())}{hint}"
            )

        base = MODELS_DIR / entry["dir"]

        if not base.exists():
            raise FileNotFoundError(
                f"模型目录不存在: {base}\n"
                f"  模型名: {self.name}\n"
                f"  已注册但文件未下载。请：\n"
                f"    1. 用 models/download_*.py 下载该模型，或\n"
                f"    2. 在 config.py 的 STATIC_MODEL_REGISTRY 里注释掉该条目"
            )

        files = entry["files"]
        for key, fname in files.items():
            p = base / fname
            if not p.exists():
                raise FileNotFoundError(
                    f"模型文件缺失: {p}\n"
                    f"  模型名: {self.name}\n"
                    f"  期望文件: {list(files.values())}"
                )

        return ModelConfig(
            name=self.name,
            type=entry["type"],
            dir=entry["dir"],
            desc=entry.get("desc", ""),
            langs=set(entry.get("langs", {"auto"})),
            streaming=entry.get("streaming", True),
            encoder=str(base / files["encoder"]) if "encoder" in files else "",
            decoder=str(base / files["decoder"]) if "decoder" in files else "",
            joiner=str(base / files["joiner"]) if "joiner" in files else "",
            tokens=str(base / files["tokens"]) if "tokens" in files else "",
            model=str(base / files["model"]) if "model" in files else "",
        )


def _suggest_similar(name: str, candidates: list[str]) -> list[str]:
    """对拼错的模型名给出建议（简单子串匹配）"""
    name_lower = name.lower()
    out = []
    for c in candidates:
        c_lower = c.lower()
        if name_lower in c_lower or c_lower in name_lower:
            out.append(c)
            continue
        keywords = re.findall(r"[a-z]+", name_lower)
        if keywords and all(k in c_lower for k in keywords[:2]):
            out.append(c)
    return out[:3]


@dataclass
class SerConfig:
    """Audio SER（SenseVoice）配置"""
    enable: bool = True
    model_dir: str = "models/sensevoice"
    language: str = "auto"
    min_duration_sec: float = 1.5
    max_duration_sec: float = 5.0
    interval_sec: float = 2.0
    num_threads: int = 2
    use_itn: bool = True

    def resolve_model_dir(self) -> Path:
        p = Path(self.model_dir)
        return p if p.is_absolute() else (ASR_ROOT / p)

    def resolve_language(self) -> str:
        code = (self.language or "auto").lower().strip()
        return code if code in SENSEVOICE_LANGS else "auto"


@dataclass
class SpeakerConfig:
    """声纹识别（CAM++）配置"""
    enable: bool = True
    model_path: str = (
        "models/model_speaker/"
        "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
    )
    data_dir: str = str(ASR_DATA_DIR / "persistent" / "speaker")
    num_threads: int = 2
    provider: str = "cpu"
    threshold: float = 0.60
    confident_threshold: float = 0.75
    max_utterance_sec: float = 30.0

    def resolve_model_path(self) -> Path:
        p = Path(self.model_path)
        return p if p.is_absolute() else (ASR_ROOT / p)

    def resolve_data_dir(self) -> Path:
        p = Path(self.data_dir)
        return p if p.is_absolute() else (ASR_ROOT / p)


# ============================================================
# 顶层配置
# ============================================================

@dataclass
class StreamConfig:
    """Stream ASR 全局配置

    优先级：
        1. data/active_models.json（由 model_manager.py 维护）
        2. 本文件内嵌默认（保证任何情况下都能跑）
    """
    # ---- 模型选择 ----
    model: str = "paraformer-streaming-zh-en"

    # ---- 采样率 ----
    sample_rate: int = 16000

    # ---- 音频块大小（毫秒）----
    chunk_ms: int = 100

    # ---- 端点检测 ----
    enable_endpoint: bool = True
    rule1_min_trailing_silence: float = 2.4
    rule2_min_trailing_silence: float = 1.2
    rule3_min_utterance_length: float = 20.0

    # ---- API ----
    host: str = "127.0.0.1"
    port: int = 8201

    # ---- 音频源 ----
    default_source: str = "mic"
    # 默认麦克风按名字匹配（比写死 device id 稳：换 USB 口 id 会变）。
    # 空字符串 = 用系统默认输入设备。
    mic_device_name: str = "麦克风阵列"

    # ---- 语言 ----
    language: str = "auto"
    sync_language_to_ser: bool = True

    # ---- ASR 分句拼接 ----
    # 相邻两句 final 的间隔小于这个毫秒数，就拼成一句再发（0 = 关闭拼接）
    merge_gap_ms: int = 500

    # ---- 断句档位（2026-10-22）----
    # merge_profile: 高(300ms) / 中(600ms, 默认) / 低(1000ms) / 自定义(merge_custom_ms)
    merge_profile: str = "中"
    merge_custom_ms: float = 600.0

    # ---- 热词 / 同音纠错（2026-10-22）----
    # 只作用于 final；命中条件：热词表内 + 拼音全等 + 只差一字 + 词长≥2
    hotwords_enable: bool = True
    hotwords_file: str = ""          # 留空 → config/hotwords.txt

    # ---- 断句判据（2026-10-22 批 2b）----
    # True：按"连续低能量时长"断句（说话中的换气不会切开）
    # False：退回旧行为（按相邻 final 间隔）
    segment_by_energy: bool = True
    # ---- 说话检测（VAD，2026-12-03）----
    # 打开后按"有没有人声"断句；模型缺失会自动退回音量判据，不会起不来。
    vad_enable: bool = True
    vad_model: str = "models/vad/silero_vad.onnx"
    vad_threshold: float = 0.5
    vad_min_silence_sec: float = 0.25

    # ---- 解码层热词（2026-10-22）----
    # hotwords_decode_enable: 是否把热词交给 sherpa 解码器（比文本纠错更根本）
    hotwords_decode_enable: bool = True
    hotwords_decode_score: float = 1.5
    hotwords_decode_file: str = ""     # 留空 → config/hotwords_decode.txt

    def resolved_merge_gap_ms(self) -> int:
        """把断句档位解析成毫秒；档位非法时退回 merge_gap_ms。"""
        presets = {"高": 300, "中": 600, "低": 1000}
        profile = (self.merge_profile or "").strip()
        if profile in presets:
            return presets[profile]
        if profile.lower() in ("自定义", "custom"):
            try:
                return int(max(150, min(2000, float(self.merge_custom_ms))))
            except (TypeError, ValueError):
                return 600
        try:
            return int(max(0, float(self.merge_gap_ms)))
        except (TypeError, ValueError):
            return 500

    # ---- 子配置 ----
    ser: SerConfig = field(default_factory=SerConfig)
    speaker: SpeakerConfig = field(default_factory=SpeakerConfig)

    # ========================================================
    # 工作模型覆盖（优先于上面所有默认值）
    # ========================================================

    def __post_init__(self):
        # ---- 1. 初始化缓存（必须放在最前，防止提前 return 漏掉）----
        # 这些属性不属于 dataclass 字段，只在本实例上存在
        self._mc_cache: Optional[ModelConfig] = None
        self._mc_cache_name: str = ""

        # ---- 2. 读取工作模型覆盖 ----
        active = _load_active_models()
        if not active:
            return   # 无 active_models.json → 用源码内嵌默认

        # ---- 主 ASR 模型 ----
        entry = active.get("ASR.stream_asr")
        if entry:
            name = entry.get("name", "")
            rel = entry.get("rel_path", "")
            resolved = None

            # 1) 名字直接命中注册表
            if name in MODEL_REGISTRY:
                resolved = name
            # 2) 用 rel_path 的目录名命中注册表
            elif rel:
                dir_name = Path(rel).name
                if dir_name in MODEL_REGISTRY:
                    resolved = dir_name

            if resolved:
                if resolved != self.model:
                    print(f"[Config] ASR.stream_asr → {resolved} "
                          f"(原: {self.model})")
                self.model = resolved
            else:
                print(f"[Config] active_models 里 ASR.stream_asr={name!r} "
                      f"不在注册表，沿用默认 {self.model}")

        # ---- SER 模型目录 ----
        entry = active.get("ASR.audio_ser")
        if entry:
            rel = _rel_to_asr_root(entry.get("rel_path", ""))
            if rel and (ASR_ROOT / rel).exists():
                if rel != self.ser.model_dir:
                    print(f"[Config] ASR.audio_ser → {rel} "
                          f"(原: {self.ser.model_dir})")
                self.ser.model_dir = rel
            else:
                print(f"[Config] active_models 里 ASR.audio_ser 路径无效"
                      f"（{rel!r}），沿用默认 {self.ser.model_dir}")

        # ---- 声纹模型 ----
        entry = active.get("ASR.speaker")
        if entry:
            rel = _rel_to_asr_root(entry.get("rel_path", ""))
            if rel and (ASR_ROOT / rel).exists():
                if rel != self.speaker.model_path:
                    print(f"[Config] ASR.speaker → {rel} "
                          f"(原: {self.speaker.model_path})")
                self.speaker.model_path = rel
            else:
                print(f"[Config] active_models 里 ASR.speaker 路径无效"
                      f"（{rel!r}），沿用默认 {self.speaker.model_path}")

    # ========================================================
    # 解析方法
    # ========================================================

    def get_model_config(self) -> ModelConfig:
        """获取当前模型的 ModelConfig（带实例级缓存）。

        首次调用时执行磁盘检查（目录 + 文件存在性），后续调用命中缓存，
        避免每次 /start 都产生不必要的 IO。

        缓存失效条件：
            - self.model 被修改
            - 手动调用 invalidate_model_cache()
        """
        if self._mc_cache is None or self._mc_cache_name != self.model:
            self._mc_cache = ModelConfig(name=self.model).resolve()
            self._mc_cache_name = self.model
        return self._mc_cache

    def invalidate_model_cache(self):
        """使模型缓存失效。

        典型用法：
            切换 self.model 后不必手动调用——下次 get_model_config()
            会自动检测到 name 变化而重新解析。

            这个方法的用途是：调用 refresh_registry() 后（例如重新扫描
            models/ 目录），强制让下一次 get_model_config() 重新解析，
            以免命中旧缓存。
        """
        self._mc_cache = None
        self._mc_cache_name = ""

    def resolve_language(self) -> str:
        code = (self.language or "auto").lower().strip()
        return code if code in SUPPORTED_LANGS else "auto"

    def get_nemotron_prompt_index(self) -> Optional[int]:
        return NEMOTRON_LANG_INDEX.get(self.resolve_language())

    def is_model_lang_supported(self, lang: Optional[str] = None) -> bool:
        lang = (lang or self.resolve_language()).lower()
        mc = self.get_model_config()
        return lang in mc.langs

# ============================================================
# YAML 配置接入（config/asr.yaml）
# ============================================================

# 只允许 yaml 覆盖「行为参数」；模型名仍然以 config/active_models.json 为准
YAML_KEYS = (
    "sample_rate", "chunk_ms", "enable_endpoint",
    "rule1_min_trailing_silence", "rule2_min_trailing_silence",
    "rule3_min_utterance_length", "host", "port", "default_source",
    "language", "merge_gap_ms", "mic_device_name",
    "merge_profile", "merge_custom_ms",
    "hotwords_enable", "hotwords_file", "segment_by_energy",
    "vad_enable", "vad_model", "vad_threshold", "vad_min_silence_sec",
)


def load_stream_config(path=None) -> "StreamConfig":
    """读取 config/asr.yaml 覆盖行为参数；文件缺失/解析失败就用代码默认值。"""
    if path is None:
        path = CONFIG_DIR / "asr.yaml"
    path = Path(path)
    if not path.exists():
        return StreamConfig()
    try:
        import yaml  # 延迟导入：没装 pyyaml 也不至于起不来
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except Exception as e:
        print(f"[Config] 读取 {path.name} 失败: {type(e).__name__}: {e}，用默认配置")
        return StreamConfig()

    kwargs = {}
    for k in YAML_KEYS:
        if k in raw and raw[k] is not None:
            kwargs[k] = raw[k]
    if raw.get("model"):
        kwargs["model"] = str(raw["model"])

    print(f"[Config] 已加载 {path.name}（覆盖 {len(kwargs)} 项）")
    return StreamConfig(**kwargs)
