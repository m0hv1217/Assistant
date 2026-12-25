"""ASR 引擎：支持 transducer / paraformer / sense_voice / 离线通用 多种模型类型"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import numpy as np
import sherpa_onnx

from .config import StreamConfig
from .engines import provider_for_type


@dataclass
class StreamResult:
    """一次识别的输出"""
    text: str
    is_final: bool
    tokens: list = None
    timestamps: list = None
    seq: int = 0
    timestamp: str = ""


# Whisper 在纯静音 / 背景音乐上会「幻听」出这种舞台提示，不是用户说的话。
# 2026-12-04 补中文那几条：whisper-small 在中文静音上稳定编出 (音乐)/(字幕)/(笑)。
_HALLUCINATION_TEXTS = {
    "(upbeat music)", "[upbeat music]", "(music)", "[music]",
    "(applause)", "[applause]", "(laughs)", "[laughter]",
    "(silence)", "[silence]", "[blank_audio]", "(背景音乐)",
    "(音乐)", "（音乐）", "(字幕)", "（字幕）", "(笑)", "（笑）",
    "(笑声)", "(掌声)", "(打字声)", "(咳嗽)", "(呼吸声)", "(风声)",
    "(no audio)", "[no audio]", "(blank)", "(背景噪音)",
}


# 这些词出现在「被括号包住的整句」里，基本就是 Whisper 给静音贴的标签
_MARKER_WORDS = (
    "music", "playing", "no audio", "blank", "silence", "applause",
    "laughter", "laughs", "upbeat", "instrumental", "background",
    "static", "noise", "musica", "silenzio",
    # 中文（2026-12-04）
    "音乐", "字幕", "掌声", "笑声", "背景", "噪音", "杂音", "静音",
    "无音频", "空白", "说话声", "鼓点", "乐器", "音效", "唱歌", "呼吸",
)


def _is_hallucination(text: str) -> bool:
    """Whisper 给静音/背景音贴的标签 → 当成幻听丢掉。

    判据（任一命中即丢）：
        1. 整句没有任何字母或数字（`[`、`...`、`♪` 这类）
        2. 整句被括号包住（或只有半边括号 —— whisper 常吐 `(字幕` 这种残缺），
           且里面含 music / 音乐 / 字幕 这类舞台提示词
        3. 整句恰好就是 music、no audio 这种词（没括号也一样）
        4. 命中已知的整句标签表
    """
    t = (text or "").strip()
    if not t:
        return True
    low = t.lower()
    if not any(c.isalnum() for c in low):
        return True
    if low in _HALLUCINATION_TEXTS:
        return True

    brackets = "([{<（【《"
    closing = ")]}>）】》"
    inner = low.strip("()[]{}<>（）【】《》 \t")
    hit = any(w in inner for w in _MARKER_WORDS)
    if hit:
        # 只有半边括号也算（whisper 会吐 "(字幕" 这种没闭合的）
        touched = (low[0] in brackets) or (low[-1] in closing)
        if touched or inner == low:
            return True

    # 整句被括号包住、里面很短（≤6 字）→ 舞台提示，如 "(用手指)"、"(咳嗽)"
    if (low[0] in brackets and low[-1] in closing and 0 < len(inner) <= 6):
        return True
    return False


class StreamEngine:
    """ASR 引擎，按模型类型自动分派。

    支持的模型类型（来自 config.MODEL_REGISTRY）：
        transducer           → OnlineRecognizer.from_transducer（流式）
        paraformer           → OnlineRecognizer.from_paraformer（流式）
        sense_voice          → OfflineRecognizer.from_sense_voice（离线）
        paraformer_offline   → OfflineRecognizer.from_paraformer（离线）
        generic_offline      → OfflineRecognizer.from_whisper（离线，兜底）

    对外接口统一：
        feed(audio_int16) → StreamResult 或 None
        force_infer()     → 仅离线模型有效
        reset()           → 重置流/缓冲

    离线模型行为：
        - 内部累积音频到 OFFLINE_MIN_SEC
        - 窗口满后一次性推理，产出 final（没有 partial）
    """

    # sherpa-onnx 不同版本可能使用的语言参数名
    _LANG_PARAM_NAMES = (
        "multilingual_prompt_index",
        "multilingualprompt_index",
        "prompt_index",
    )

    # 离线模型的窗口参数
    OFFLINE_MIN_SEC = 1.5
    OFFLINE_MAX_SEC = 8.0

    # 流式类型集合（用于快速判断）
    STREAMING_TYPES = {"transducer", "paraformer"}
    OFFLINE_TYPES = {"sense_voice", "paraformer_offline", "generic_offline"}

    # 「说完一段再识别」的类型：不按 OFFLINE_MIN_SEC 固定窗口切句（那样会把
    # 一句话拦腰砍断），改由会话检测到静音后调用 take_audio()/infer_audio()。
    SILENCE_FLUSH_TYPES = {"generic_offline"}

    def __init__(self, config: Optional[StreamConfig] = None):
        self.cfg = config or StreamConfig()
        self._seq = 0
        self._lock = threading.Lock()

        # 解析模型配置
        self._mc = self.cfg.get_model_config()

        # 按模型类型找引擎 provider（C3 轻量适配层；未知类型在 _init_recognizer 里报中文错）
        self._provider = provider_for_type(self._mc.type)

        # 加载识别器（由 provider 分派初始化；现有 sherpa-onnx 逻辑不变）
        self._init_recognizer()

        # 按类型准备运行时状态
        _is_streaming = (self._provider.is_streaming(self._mc.type)
                         if self._provider is not None
                         else self._mc.type in self.STREAMING_TYPES)
        self._is_streaming = _is_streaming
        if self._is_streaming:
            self._stream = self.recognizer.create_stream()
            print(f"[StreamEngine] 流式模型已加载: {self._mc.name}")
            print(f"[StreamEngine]   类型={self._mc.type}  "
                  f"language={self.cfg.resolve_language()}")
        elif self._mc.type in self.OFFLINE_TYPES or self._provider is not None:
            self._buffer: list[np.ndarray] = []
            self._buffer_len = 0
            self._min_samples = int(self.OFFLINE_MIN_SEC * self.cfg.sample_rate)
            self._max_samples = int(self.OFFLINE_MAX_SEC * self.cfg.sample_rate)
            print(f"[StreamEngine] 离线模型已加载: {self._mc.name}")
            print(f"[StreamEngine]   类型={self._mc.type}  "
                  f"language={self.cfg.resolve_language()}  "
                  f"窗口={self.OFFLINE_MIN_SEC}-{self.OFFLINE_MAX_SEC}s")
            print(f"[StreamEngine]    离线模型无 partial，只有 final")
        else:
            raise ValueError(f"未知模型类型: {self._mc.type}（来自 {self._mc.name}）")

    # ========================================================
    # 初始化（按类型分派）
    # ========================================================

    def _silence_flush(self) -> bool:
        types = getattr(self._provider, "silence_flush_types", None) or self.SILENCE_FLUSH_TYPES
        return self._mc.type in types

    def _init_recognizer(self):
        mc = self._mc

        # 通用文件检查
        from pathlib import Path
        file_map = {
            "encoder": mc.encoder,
            "decoder": mc.decoder,
            "joiner":  mc.joiner,
            "tokens":  mc.tokens,
            "model":   mc.model,
        }
        for key, p in file_map.items():
            if p and not Path(p).exists():
                raise FileNotFoundError(f"{key} 文件不存在: {p}")

        # 按类型分派：交给引擎 provider（C3 轻量适配层；未知类型给中文错误）
        provider = provider_for_type(mc.type)
        if provider is None:
            raise ValueError(f"未知模型类型: {mc.type}（来自 {mc.name}）——没有引擎 provider 认领")
        provider.init_recognizer(self)

    # ---------- 流式：transducer ----------

    def _hotwords_compatible(self, hw_path) -> bool:
        """当前模型的词表能否直接喂热词：需要「裸字/裸词」token。

        x-asr 这类模型每字都带 ▁ 前缀（▁客），sherpa 的热词编码器找的是 `客`，
        于是整行被跳过、stderr 刷屏。这里提前判断，不兼容就不启用。
        """
        from pathlib import Path      # engine.py 里 Path 是函数内局部导入，这里必须自己导
        try:
            tokens_path = Path(getattr(self._mc, "tokens", "") or "")
            if not tokens_path.is_file():
                return True                      # 拿不到词表就不拦，交给 sherpa
            vocab = set()
            for line in tokens_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip():
                    vocab.add(line.rsplit(" ", 1)[0])
            first = ""
            for line in Path(hw_path).read_text(encoding="utf-8").splitlines():
                if line.strip():
                    first = line.strip()
                    break
            if not first:
                return False
            # 取第一个词里的中文，看词表里有没有裸字形式
            chars = [c for c in first if "\u4e00" <= c <= "\u9fff"]
            if not chars:
                return True
            return any(c in vocab for c in chars)
        except Exception:
            return True

    def _decode_hotwords_path(self):
        """解码层热词文件路径；未启用/不存在/绑定不支持时返回 None。"""
        try:
            if not getattr(self.cfg, "hotwords_decode_enable", False):
                return None
            import inspect

            params = inspect.signature(
                sherpa_onnx.OnlineRecognizer.from_transducer).parameters
            if "hotwords_file" not in params:
                print("[StreamEngine] 当前 sherpa-onnx 不支持 hotwords_file，跳过热词")
                return None
            from pathlib import Path as _P

            root = _P(__file__).resolve().parents[2]
            p = (getattr(self.cfg, "hotwords_decode_file", "") or "").strip()
            path = _P(p) if p else root / "config" / "hotwords_decode.txt"
            if not path.is_absolute():
                path = root / path
            if not path.exists():
                print(f"[StreamEngine] 热词文件不存在: {path}")
                return None
            return path
        except Exception as e:
            print(f"[StreamEngine] 热词初始化跳过: {type(e).__name__}: {e}")
            return None

    def _init_transducer(self):
        """Nemotron 等 transducer 模型（流式）"""
        mc = self._mc
        base_kwargs = dict(
            tokens=mc.tokens,
            encoder=mc.encoder,
            decoder=mc.decoder,
            joiner=mc.joiner,
            num_threads=2,
            sample_rate=self.cfg.sample_rate,
            feature_dim=80,
            decoding_method="greedy_search",
            enable_endpoint_detection=self.cfg.enable_endpoint,
            rule1_min_trailing_silence=self.cfg.rule1_min_trailing_silence,
            rule2_min_trailing_silence=self.cfg.rule2_min_trailing_silence,
            rule3_min_utterance_length=self.cfg.rule3_min_utterance_length,
        )

        # ---- 解码层热词（2026-10-22）----
        hw = self._decode_hotwords_path()
        if hw is not None and "nemotron" in self._mc.name.lower():
            print(f"[StreamEngine] 热词跳过：{self._mc.name} 是 NeMo 转写模型，"
                  f"只支持贪心解码（sherpa 的 NeMo 实现不认 modified_beam_search）")
            hw = None
        if hw is not None and not self._hotwords_compatible(hw):
            print(f"[StreamEngine] 热词跳过：{self._mc.name} 的词表用「▁字」形式，"
                  f"sherpa 热词编码器需要裸字 token（中文热词在该模型上无效）")
            print(f"[StreamEngine]   → 仍可用文本层同音纠错（config/hotwords.txt + textfix）")
            hw = None
        if hw is not None:
            base_kwargs["hotwords_file"] = str(hw)
            base_kwargs["hotwords_score"] = float(
                getattr(self.cfg, "hotwords_decode_score", 1.5))
            # sherpa-onnx 硬性要求：用 hotwords_file 必须配 modified_beam_search，
            # 否则 recognizer 构造直接抛错（踩过：启动失败 + 前端反复点"启动"）
            base_kwargs["decoding_method"] = "modified_beam_search"
            print(f"[StreamEngine] 解码层热词: {hw.name}"
                  f"（score={base_kwargs['hotwords_score']}，"
                  f"decoding=modified_beam_search）")

        lang_code = self.cfg.resolve_language()
        lang_idx = self.cfg.get_nemotron_prompt_index()

        # ---- auto 或模型不支持该语言 → 用默认 ----
        if lang_idx is None:
            self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**base_kwargs)
            print(f"[StreamEngine] language=auto，使用模型默认 prompt")
            return

        if lang_code not in mc.langs:
            self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**base_kwargs)
            print(f"[StreamEngine] language={lang_code} 不被 {mc.name} 支持"
                  f"（支持: {sorted(mc.langs)}），使用默认")
            return

        # ---- 非 auto：尝试传语言参数 ----
        applied_key: Optional[str] = None
        for key in self._LANG_PARAM_NAMES:
            try:
                self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                    **base_kwargs, **{key: lang_idx},
                )
                applied_key = key
                break
            except TypeError:
                continue
            except Exception as e:
                print(f"[StreamEngine] 语言参数 {key} 失败: {type(e).__name__}: {e}")
                continue

        if applied_key is None:
            self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(**base_kwargs)
            print(f"[StreamEngine]  当前 sherpa-onnx Python 绑定不支持语言参数，"
                  f"降级到 auto（请求 language={lang_code}）")
        else:
            print(f"[StreamEngine] 语言参数已应用: "
                  f"{applied_key}={lang_idx} (language={lang_code})")

    # ---------- 流式：paraformer ----------

    def _init_paraformer(self):
        """Paraformer 流式模型（中英双语）"""
        mc = self._mc
        self.recognizer = sherpa_onnx.OnlineRecognizer.from_paraformer(
            tokens=mc.tokens,
            encoder=mc.encoder,
            decoder=mc.decoder,
            num_threads=2,
            sample_rate=self.cfg.sample_rate,
            feature_dim=80,
            decoding_method="greedy_search",
            enable_endpoint_detection=self.cfg.enable_endpoint,
            rule1_min_trailing_silence=self.cfg.rule1_min_trailing_silence,
            rule2_min_trailing_silence=self.cfg.rule2_min_trailing_silence,
            rule3_min_utterance_length=self.cfg.rule3_min_utterance_length,
        )
        # Paraformer 中英双语，自动检测，不需要语言参数

    # ---------- 离线：sense_voice ----------

    def _init_sense_voice(self):
        """SenseVoice 离线模型（中/英/日/韩/粤 + 情感 + 事件）"""
        mc = self._mc
        lang = self.cfg.resolve_language()
        if lang not in mc.langs:
            lang = "auto"

        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=mc.model,
            tokens=mc.tokens,
            num_threads=2,
            use_itn=True,
            language=lang,
        )

    # ---------- 离线：paraformer_offline ----------

    def _init_paraformer_offline(self):
        """Paraformer 离线模型（整段高精度）"""
        mc = self._mc
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(
            paraformer=mc.model,        # 注意：离线接口参数名是 paraformer=
            tokens=mc.tokens,
            num_threads=2,
            sample_rate=self.cfg.sample_rate,
            feature_dim=80,
            decoding_method="greedy_search",
            debug=False,
        )

    # ---------- 离线：generic_offline（兜底）----------

    def _init_generic_offline(self):
        """通用离线模型兜底——尝试 Whisper 接口"""
        mc = self._mc
        # Whisper 的语言参数：空字符串 = 自动判语言。
        # 传 "auto" 它不认识（会当成非法语言码），所以这里做一次转换。
        lang = self.cfg.resolve_language()
        whisper_lang = "" if lang in ("", "auto") else lang
        try:
            self.recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=mc.encoder or mc.model,
                decoder=mc.decoder or mc.model,
                tokens=mc.tokens,
                # 4 线程：实测比 2 线程快 16%~22%（6 线程收益很小，留核给采集/其它服务）
                num_threads=4,
                language=whisper_lang,
                task="transcribe",
                tail_paddings=-1,
            )
            print(f"[StreamEngine] generic_offline 用 Whisper 接口加载成功"
                  f"（language={whisper_lang or '自动判定'}）")
        except Exception as e:
            print(f"[StreamEngine]  generic_offline 无法加载: {type(e).__name__}: {e}")
            print(f"[StreamEngine]   目录内文件结构: "
                  f"model={bool(mc.model)} encoder={bool(mc.encoder)} "
                  f"decoder={bool(mc.decoder)} tokens={bool(mc.tokens)}")
            print(f"[StreamEngine]   请手动在 config.py 里指定正确的 type，"
                  f"或在 engine.py 里加新的加载分支")
            raise

    # ========================================================
    # 主接口：feed
    # ========================================================

    def feed(self, audio_int16: np.ndarray) -> Optional[StreamResult]:
        """送入一块 int16 音频，返回识别结果或 None。

        - 流式：每次调用可能返回 partial 或 final
        - 离线：累积到窗口满才返回 final
        """
        if self._is_streaming:
            return self._feed_online(audio_int16)
        return self._feed_offline(audio_int16)

    # ---------- 流式 ----------

    def _feed_online(self, audio_int16: np.ndarray) -> Optional[StreamResult]:
        with self._lock:
            samples = audio_int16.astype(np.float32) / 32768.0
            self._stream.accept_waveform(self.cfg.sample_rate, samples)

            while self.recognizer.is_ready(self._stream):
                self.recognizer.decode_stream(self._stream)

            # sherpa-onnx 1.13.8：优先 get_result_all
            try:
                result = self.recognizer.get_result_all(self._stream)
            except AttributeError:
                result = self.recognizer.get_result(self._stream)

            text = getattr(result, "text", "") or ""
            if not text.strip():
                return None

            is_final = self.recognizer.is_endpoint(self._stream)

            self._seq += 1
            out = StreamResult(
                text=text.strip(),
                is_final=is_final,
                tokens=getattr(result, "tokens", None),
                timestamps=getattr(result, "timestamps", None),
                seq=self._seq,
                timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            )

            if is_final:
                self.recognizer.reset(self._stream)

            return out

    # ---------- 离线 ----------

    def _feed_offline(self, audio_int16: np.ndarray) -> Optional[StreamResult]:
        """累积音频，窗口满时一次性推理"""
        if audio_int16 is None or len(audio_int16) == 0:
            return None

        self._buffer.append(audio_int16)
        self._buffer_len += len(audio_int16)

        # 整段模式：不按 1.5 秒固定窗口切句（会砍断一句话），
        # 只留 8 秒兜底，正常断句交给会话的静音检测。
        min_samples = (self._max_samples
                       if self._silence_flush()
                       else self._min_samples)
        if self._buffer_len < min_samples:
            return None

        audio = np.concatenate(self._buffer)
        self._buffer = []
        self._buffer_len = 0

        if len(audio) > self._max_samples:
            audio = audio[-self._max_samples:]

        return self._infer_offline(audio)

    def _infer_offline(self, audio_int16: np.ndarray) -> Optional[StreamResult]:
        """对一段音频做离线推理，返回 final。

        对 sense_voice / paraformer_offline / generic_offline 通用：
            create_stream → accept_waveform → decode_stream → stream.result
        """
        try:
            with self._lock:
                samples = audio_int16.astype(np.float32) / 32768.0
                stream = self.recognizer.create_stream()
                stream.accept_waveform(self.cfg.sample_rate, samples)
                self.recognizer.decode_stream(stream)
                result = stream.result

            text = (getattr(result, "text", "") or "").strip()
            if not text:
                return None

            # 整段模式：whisper 在静音/背景音上会幻听出 "(upbeat music)" 这类
            # 舞台提示，丢掉，别让它冒充用户说的话。
            if self._silence_flush() \
                    and _is_hallucination(text):
                print(f"[StreamEngine] 丢掉幻听标记: {text[:40]}")
                return None

            self._seq += 1
            return StreamResult(
                text=text,
                is_final=True,
                tokens=None,
                timestamps=None,
                seq=self._seq,
                timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
            )
        except Exception as e:
            print(f"[StreamEngine] 离线推理失败: {type(e).__name__}: {e}")
            return None

    # ========================================================
    # 其他接口
    # ========================================================

    def force_infer(self) -> Optional[StreamResult]:
        """
        强制对当前缓冲做一次推理。
        仅对离线模型有效——流式模型无需此操作。
        """
        if self._is_streaming or self._mc.type not in self.OFFLINE_TYPES:
            return None

        if self._buffer_len == 0:
            return None

        audio = np.concatenate(self._buffer)
        self._buffer = []
        self._buffer_len = 0

        if len(audio) > self._max_samples:
            audio = audio[-self._max_samples:]

        return self._infer_offline(audio)

    # ---------- 整段模式：给会话用的取音频 / 识别接口 ----------

    def take_audio(self):
        """把缓冲里的音频整块取走并清空（线程安全）。

        给 deps.StreamSession 用：它检测到静音后把这段音频交给后台线程识别，
        采集线程可以立刻接着收下一段。
        """
        with self._lock:
            if self._buffer_len == 0:
                return None
            audio = (np.concatenate(self._buffer) if len(self._buffer) > 1
                     else self._buffer[0])
            self._buffer = []
            self._buffer_len = 0
            return audio

    def infer_audio(self, audio_int16):
        """对给定音频做一次离线推理（线程安全，供后台线程调用）"""
        if audio_int16 is None or len(audio_int16) == 0:
            return None
        return self._infer_offline(audio_int16)

    def reset(self):
        """重置流/缓冲"""
        with self._lock:
            if self._is_streaming:
                self.recognizer.reset(self._stream)
            elif self._mc.type in self.OFFLINE_TYPES or not self._is_streaming:
                self._buffer = []
                self._buffer_len = 0
            self._seq = 0

    # ========================================================
    # 属性
    # ========================================================

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def language(self) -> str:
        return self.cfg.resolve_language()

    @property
    def model_name(self) -> str:
        return self._mc.name

    @property
    def model_type(self) -> str:
        return self._mc.type

    @property
    def is_streaming(self) -> bool:
        return bool(getattr(self, "_is_streaming", self._mc.type in self.STREAMING_TYPES))

    @property
    def buffer_seconds(self) -> float:
        """离线模型当前缓冲的音频秒数"""
        if getattr(self, "_is_streaming", self._mc.type in self.STREAMING_TYPES):
            return 0.0
        return self._buffer_len / self.cfg.sample_rate