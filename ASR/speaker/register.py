#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
register.py —— 声纹注册核心逻辑（从 tests/register_speaker.py 提炼）

职责：
    录音采集（可注入）→ SpeakerExtractor 抽向量 → SpeakerRegistry 入库

特点：
    - **默认从 config/active_models.json 读 ASR.speaker 模型**
      （在 model_manager.py 里切换模型后，注册脚本自动同步）
    - 默认一次录 8 段，覆盖不同内容 / 音量 / 距离
    - **纯内存处理，不保存原始音频**（只落盘 192 维声纹向量）
    - 支持同名追加（多次运行累加）

数据存储：
    ASR/data/speaker/
    ├── speakers.db
    └── embeddings/{hash}.npy

不保存的内容：
    ✗ 原始录音 .wav —— 录音后立即丢弃

用法：
    # 交互式注册（CLI 走这里）
    from speaker.register import run
    run(samples=8)

    # API 复用：自己提供音频源
    # 音频源签名：(duration_sec, sample_rate) -> int16 ndarray 或 None
    from speaker.register import SpeakerRegistrar
    reg = SpeakerRegistrar()
    reg.load()
    reg.register_audio("张三", audio_int16, gender="M", age=24)
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from .extractor import SpeakerExtractor
from .registry import SpeakerRegistry


# ============================================================
# 路径
# ============================================================

ASR_ROOT = Path(__file__).resolve().parent.parent
ASSISTANT_ROOT = ASR_ROOT.parent
ACTIVE_MODELS_PATH = ASSISTANT_ROOT / "config" / "active_models.json"

# ---- 旧版位置（仅作兼容回退，正常走 config/active_models.json）----
LEGACY_ACTIVE_MODELS_PATH = ASSISTANT_ROOT / "data" / "active_models.json"

# ---- 内置默认模型（当 active_models.json 不可用时使用）----
DEFAULT_MODEL_FALLBACK = (
    "models/model_speaker/"
    "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
)

DEFAULT_DATA_DIR = "data/speaker"


# ============================================================
# 录制参数
# ============================================================

SAMPLE_RATE = 16000
DURATION_SEC = 5.0
DEFAULT_SAMPLES = 8

# ---- 音量门限（dB，低于此值视为静音）----
MIN_DB = -50.0

# ---- 音频源签名：给定（时长, 采样率）返回 int16 数组，失败返回 None ----
AudioSource = Callable[[float, int], Optional[np.ndarray]]


# ---- 录制内容模板（覆盖不同场景）----
PROMPTS = [
    "随便说点什么，比如『今天天气不错，适合出门走走』",
    "念一段数字，比如『一二三四五六七八九十』",
    "说一句日常对话，比如『我想喝杯咖啡』",
    "说一句疑问句，比如『你吃饭了吗？』",
    "说一句感叹句，比如『今天真是个好消息！』",
    "轻声说一句，比如『嗯，我知道了』",
    "正常语速念一句话，比如『这是一段用于测试的录音』",
    "再说一句完整的句子，比如『明天要早起，今晚得早点睡』",
    "（备用）随便说点别的",
    "（备用）随便说点别的",
    "（备用）随便说点别的",
    "（备用）随便说点别的",
]


# ============================================================
# 模型选择
# ============================================================

def _rel_to_asr_root(rel_from_project: str) -> Optional[Path]:
    """把 active_models.json 的 rel_path（相对 Assistant/）转成绝对路径"""
    if not rel_from_project:
        return None
    parts = Path(rel_from_project).parts
    if len(parts) < 2 or parts[0] != "ASR":
        return None
    return ASR_ROOT / Path(*parts[1:])


def _read_speaker_entry(active_path: Path) -> Optional[Path]:
    """从指定 active_models.json 读 ASR.speaker 模型路径"""
    if not active_path.exists():
        return None
    try:
        data = json.loads(active_path.read_text(encoding="utf-8"))
        entry = (data.get("active") or {}).get("ASR.speaker")
        if not entry:
            return None
        p = _rel_to_asr_root(entry.get("rel_path", ""))
        if p and p.exists():
            return p
        return None
    except Exception as e:
        print(f"[警告] 读取 active_models.json 失败: {e}")
        return None


def _load_active_speaker_model() -> Optional[Path]:
    """从 active_models.json 读 ASR.speaker 模型路径

    优先 config/active_models.json（model_manager.py 维护的位置）；
    为兼容旧版目录结构，仍回退到 data/active_models.json。
    """
    active = _read_speaker_entry(ACTIVE_MODELS_PATH)
    if active is not None:
        return active
    return _read_speaker_entry(LEGACY_ACTIVE_MODELS_PATH)


def resolve_model_path(cli_model: Optional[str]) -> Path:
    """按优先级确定模型路径：
        1. 命令行 --model
        2. active_models.json 的 ASR.speaker
        3. 内置默认
    """
    if cli_model:
        return Path(cli_model)

    active = _load_active_speaker_model()
    if active is not None:
        return active

    # 内置默认（相对 ASR_ROOT）
    return ASR_ROOT / DEFAULT_MODEL_FALLBACK


# ============================================================
# 录音工具
# ============================================================

def record_audio(duration_sec: float, sample_rate: int) -> Optional[np.ndarray]:
    """录一段音频，返回 int16 数组（纯内存，不落盘）"""
    try:
        import sounddevice as sd
    except ImportError:
        print("[错误] 缺少 sounddevice: pip install sounddevice")
        return None

    n_samples = int(duration_sec * sample_rate)
    try:
        audio = sd.rec(
            n_samples, samplerate=sample_rate,
            channels=1, dtype="int16",
        )
        sd.wait()
        return audio.reshape(-1)
    except Exception as e:
        print(f"[错误] 录音失败: {type(e).__name__}: {e}")
        return None


def countdown(seconds: int = 3):
    """倒计时"""
    for i in range(seconds, 0, -1):
        print(f"   {i}...", end="", flush=True)
        time.sleep(1)
    print()


def _audio_db(audio_int16: np.ndarray) -> float:
    """int16 → dB"""
    x = audio_int16.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return max(-80.0, 20.0 * np.log10(rms + 1e-12))


def _db_level(db: float) -> str:
    """dB 分级（与 check_audio_level.py 保持一致）"""
    if db > -20:
        return "LOUD"
    if db > -35:
        return "OK  "
    if db > -50:
        return "LOW "
    return "SIL "


# ============================================================
# 注册核心（可复用，不涉及任何交互）
# ============================================================

class SpeakerRegistrar:
    """声纹注册核心：音频 → SpeakerExtractor → SpeakerRegistry

    参数：
        model_path: 模型路径；None → 走 resolve_model_path 的优先级链
        data_dir:   数据根目录（相对路径按 ASR/ 解析）
        sample_rate: 采样率（固定 16000）
        duration:   每段录音时长（秒）
        audio_source: 音频源，签名 (duration_sec, sample_rate) -> int16 ndarray
                      默认 record_audio（sounddevice 实时录音）；
                      传入自己的函数即可换成文件/内存/流式音频，便于 API 复用
        threshold / confident_threshold: 透传给 SpeakerRegistry
    """

    def __init__(self,
                 model_path: Optional[str] = None,
                 data_dir: str = DEFAULT_DATA_DIR,
                 sample_rate: int = SAMPLE_RATE,
                 duration: float = DURATION_SEC,
                 audio_source: Optional[AudioSource] = None,
                 threshold: float = 0.60,
                 confident_threshold: float = 0.75):
        self.model_path = resolve_model_path(model_path)
        self.data_dir = data_dir
        self.sample_rate = sample_rate
        self.duration = duration
        self.audio_source = audio_source or record_audio
        self.threshold = threshold
        self.confident_threshold = confident_threshold

        self.extractor: Optional[SpeakerExtractor] = None
        self._registry: Optional[SpeakerRegistry] = None

    # ---------------- 模型 ----------------

    def load(self) -> bool:
        """创建提取器并预热（触发模型真正加载）。可重复调用，只真正加载一次。"""
        if self.extractor is None:
            self.extractor = SpeakerExtractor(
                model_path=self.model_path, sample_rate=self.sample_rate,
            )
            # 预热（触发模型真正加载）
            dummy = np.zeros(16000, dtype=np.int16)
            _ = self.extractor.extract(dummy)
        return self.extractor.is_loaded

    @property
    def embedding_dim(self) -> int:
        return self.extractor.embedding_dim if self.extractor is not None else 0

    def extract(self, audio_int16: np.ndarray) -> Optional[np.ndarray]:
        """音频 → 声纹向量（失败 / 太短 / 太安静 → None）"""
        self.load()
        return self.extractor.extract(audio_int16)

    # ---------------- 声纹库 ----------------

    @property
    def registry(self) -> SpeakerRegistry:
        """声纹库（首次访问时创建）"""
        if self._registry is None:
            # 数据目录：相对路径 → 相对 ASR_ROOT
            data_dir = self.data_dir
            if not Path(data_dir).is_absolute():
                data_dir = str(ASR_ROOT / data_dir)
            self._registry = SpeakerRegistry(
                data_dir=data_dir,
                threshold=self.threshold,
                confident_threshold=self.confident_threshold,
            )
        return self._registry

    def count_of(self, name: str) -> int:
        """某人当前样本数（未注册 → 0）"""
        row = self.registry.get(name)
        return row.num_samples if row else 0

    def register_embedding(self, name: str, embedding: np.ndarray,
                           gender: str = "?", age: int = 0) -> tuple[Path, int]:
        """直接把向量入库（同名累加），返回 (向量文件路径, 当前样本数)"""
        return self.registry.register(
            name=name, embedding=embedding, gender=gender, age=age,
        )

    def register_audio(self, name: str, audio_int16: np.ndarray,
                       gender: str = "?", age: int = 0) -> Optional[tuple[Path, int]]:
        """音频 → 向量 → 入库；提取失败返回 None"""
        emb = self.extract(audio_int16)
        if emb is None:
            return None
        return self.register_embedding(name, emb, gender=gender, age=age)

    def register_many(self, name: str, audios, gender: str = "?",
                      age: int = 0) -> list[Optional[tuple[Path, int]]]:
        """批量入库（逐段；失败段记为 None）。纯内存，不落盘原始音频。"""
        out = []
        for audio in audios:
            out.append(self.register_audio(name, audio, gender=gender, age=age))
        return out

    def capture(self, duration: Optional[float] = None) -> Optional[np.ndarray]:
        """按注入的音频源采一段（默认实时录音）"""
        return self.audio_source(
            self.duration if duration is None else duration, self.sample_rate,
        )


# ============================================================
# 交互式主流程（CLI 调用）
# ============================================================

def run(samples: int = DEFAULT_SAMPLES,
        model: Optional[str] = None,
        data_dir: str = DEFAULT_DATA_DIR,
        duration: float = DURATION_SEC,
        audio_source: Optional[AudioSource] = None) -> int:
    """交互式声纹注册（原 tests/register_speaker.py 的 main 流程）

    返回 0 表示至少成功一段，1 表示全部失败 / 被取消。
    """
    model_path = resolve_model_path(model)
    if not model_path.exists():
        print(f"[错误] 模型不存在: {model_path}")
        print(f"        提示：可用 --model 指定，或先运行 model_manager.py 设置")
        return 1

    # ---- 打印头部 ----
    print()
    print("=" * 78)
    print(" 声纹注册工具")
    print("=" * 78)
    print(f" 模型: {model_path.name}")
    print(f"       路径: {model_path}")
    print(f" 数据: {data_dir}")
    print(f" 采样: {samples} 段 × {duration:.0f} 秒")
    print("=" * 78)
    print()

    # ---- 输入信息 ----
    try:
        name = input("姓名（如：张三）: ").strip()
        if not name:
            print("[取消] 姓名为空")
            return 1

        gender = input("性别 [M/F，回车跳过]: ").strip().upper() or "?"
        if gender not in ("M", "F", "?"):
            gender = "?"

        age_str = input("年龄 [回车跳过]: ").strip()
        age = int(age_str) if age_str.isdigit() else 0
    except (KeyboardInterrupt, EOFError):
        print("\n[取消]")
        return 1

    # ---- 加载模型 ----
    print()
    print("=" * 78)
    print(" 加载模型...")
    print("=" * 78)

    registrar = SpeakerRegistrar(
        model_path=model_path,
        data_dir=data_dir,
        sample_rate=SAMPLE_RATE,
        duration=duration,
        audio_source=audio_source,
    )

    if not registrar.load():
        print("[错误] 模型加载失败")
        return 1

    print(f" ✓ 加载完成 (dim={registrar.embedding_dim})")

    # 触发声纹库加载（放在模型之后，保持与原脚本一致的输出顺序）
    reg = registrar.registry

    # ---- 检查是否已注册 ----
    existing = reg.get(name)
    existing_count = existing.num_samples if existing else 0

    if existing is not None:
        print()
        print(f" ⚠️  {name} 已存在，当前 {existing_count} 个样本")

        # 显示库里的所有人
        print()
        print(" 现有声纹库:")
        for r in reg.list_persons():
            g = {"M": "男", "F": "女"}.get(r.gender, "?")
            print(f"   [{r.id}] {r.name:<12s} {g} {r.age:>3d}岁  "
                  f"样本 {r.num_samples:>2d}")

        print()
        try:
            ans = input(f" 继续追加 {samples} 段？[Y/n]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\n[取消]")
            return 1
        if ans not in ("", "y", "yes"):
            print("[取消]")
            return 1

    # ---- 录音 ----
    print()
    print("=" * 78)
    print(f" 开始录制 {name} 的声纹")
    print("=" * 78)
    print()
    print(" 提示：")
    print("   - 安静环境下效果最佳（不要放音乐/开电视）")
    print("   - 每段 5 秒，正常语速，不要刻意变声")
    print("   - 麦克风距离 20-30cm 为主，偶尔拉远到 50cm")
    print("   - 说不同内容效果更好（覆盖不同音素）")
    print(f"   - 建议目标：每人累计 8-12 段")
    print()
    print(" 注意：录音只用于提取声纹，**不会保存原始音频**")
    print()

    success = 0
    fail = 0

    for i in range(samples):
        prompt = PROMPTS[i] if i < len(PROMPTS) else f"第 {i + 1} 段"

        print(f"\n[{i + 1}/{samples}] {prompt}")

        try:
            input(" 按回车开始录制（3 秒倒计时，Ctrl+C 中止）...")
        except (KeyboardInterrupt, EOFError):
            print("\n[中断]")
            break

        countdown(3)
        print(f" 🎤 录音中（{duration:.0f} 秒）...")
        audio = registrar.capture(duration)

        if audio is None:
            print(" ✗ 录音失败，跳过")
            fail += 1
            continue

        # 音量检查
        db = _audio_db(audio)
        level = _db_level(db)
        print(f" 音量: [{level}] {db:6.1f} dB")

        if db < MIN_DB:
            print(" ⚠️  音量太低（< -50 dB），跳过")
            print("     建议：靠近麦克风，或提高说话音量")
            fail += 1
            continue

        # 提取声纹
        emb = registrar.extract(audio)
        if emb is None:
            print(" ✗ 声纹提取失败（音频太短 / 太安静）")
            fail += 1
            continue

        # 注册
        try:
            path, count = reg.register(
                name=name, embedding=emb,
                gender=gender, age=age,
            )
            success += 1
            print(f" ✓ 已录入（{name} 累计 {count} 个样本）")
        except Exception as e:
            print(f" ✗ 注册失败: {type(e).__name__}: {e}")
            fail += 1

    # ---- 汇总 ----
    print()
    print("=" * 78)
    print(f" 本次结果: 成功 {success} 段, 失败 {fail} 段")
    print("=" * 78)

    # 打印当前库
    print()
    print(" 当前声纹库:")
    rows = reg.list_persons()
    if not rows:
        print("   (空)")
    else:
        for r in rows:
            g = {"M": "男", "F": "女"}.get(r.gender, "?")
            marker = "  ←" if r.name == name else ""
            print(f"   [{r.id}] {r.name:<12s} {g} {r.age:>3d}岁  "
                  f"样本 {r.num_samples:>2d}  {r.created_at}{marker}")
    print()
    print(f" 总人数: {len(rows)}")

    # 该用户当前样本数
    if success > 0:
        after = reg.get(name)
        after_count = after.num_samples if after else 0
        print(f" {name} 当前样本数: {after_count}")

        # 目标提示
        if after_count < 8:
            print(f" 💡 建议继续补录 {8 - after_count} 段以上，达到 8 段")
        elif after_count < 12:
            print(f" 💡 建议继续补录 {12 - after_count} 段以上，达到 12 段")
        else:
            print(f" ✓ 样本充足，可以开始测试声纹识别效果")

    print()

    return 0 if success > 0 else 1
