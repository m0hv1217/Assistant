"""全局单例 + SSE 订阅管理 + Audio SER + 声纹识别集成"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from typing import Optional

import numpy as np

from ..config import StreamConfig
from ..engine import StreamEngine, StreamResult
from ..capture import MicCapture, LoopbackCapture, PhoneCapture


# ---- 服务启动时间（供 uptime 计算）----
_start_time = time.time()

# SER 轮询间隔（秒）—— worker 每产出一个新向量，最多延迟这么久推送
_SER_POLL_INTERVAL = 0.3


# ============================================================
# 时间戳 / 音频响度工具（纯 ASCII，兼容 Windows 终端）
# ============================================================

def _ts() -> str:
    """返回 [HH:MM:SS.mmm] 格式时间戳"""
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


# ---- 音频响度打印（诊断用）----
_audio_dbg_lock = threading.Lock()
_audio_dbg_last_print = 0.0
_AUDIO_DBG_INTERVAL = 1.0     # 每 1 秒打印一次
_AUDIO_DBG_ENABLED = True     # 全局开关


def _calc_db(audio_int16: np.ndarray) -> float:
    """int16 → dB（-80 ~ 0）"""
    if audio_int16 is None or len(audio_int16) == 0:
        return -80.0
    x = audio_int16.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return max(-80.0, 20.0 * np.log10(rms + 1e-12))


def _db_bar(db: float, width: int = 30) -> str:
    """可视化进度条（纯 ASCII）"""
    db = max(-80.0, min(0.0, db))
    ratio = (db + 80) / 80
    filled = int(width * ratio)
    bar = "#" * filled + "-" * (width - filled)
    if db > -20:
        level = "LOUD"
    elif db > -35:
        level = "OK  "
    elif db > -50:
        level = "LOW "
    else:
        level = "SIL "
    return f"[{level}] [{bar}] {db:6.1f} dB"


def _maybe_print_audio_level(audio_int16: np.ndarray):
    """周期性打印音频响度（诊断用）"""
    global _audio_dbg_last_print
    if not _AUDIO_DBG_ENABLED:
        return
    now = time.time()
    with _audio_dbg_lock:
        if now - _audio_dbg_last_print < _AUDIO_DBG_INTERVAL:
            return
        _audio_dbg_last_print = now
    db = _calc_db(audio_int16)
    print(f"{_ts()} [Audio] {_db_bar(db)}")


# ============================================================
# source 标识派生
# ============================================================

def _detect_source_from_engine(engine: Optional[StreamEngine]) -> str:
    """根据 engine 的类型和模型名派生 source 标识。

    供前端区分事件来源（显示标签、双路去重、日志）。

    映射：
        transducer + x-asr / zipformer  → "x-asr"
        transducer + nemotron           → "nemotron"
        transducer + 其他               → "transducer"
        paraformer                      → "paraformer"
        sense_voice                     → "sensevoice"
        其他 / 未知                     → "unknown"
    """
    if engine is None:
        return "unknown"

    try:
        model_type = (engine.model_type or "").lower()
        model_name = (engine.model_name or "").lower()
    except Exception:
        return "unknown"

    if model_type == "transducer":
        if "x-asr" in model_name or "zipformer" in model_name:
            return "x-asr"
        if "nemotron" in model_name:
            return "nemotron"
        return "transducer"

    if model_type == "paraformer":
        return "paraformer"

    if model_type == "sense_voice":
        return "sensevoice"

    # 整段模式（Whisper）：标签就叫 whisper，Controller 会当主 ASR 对待
    if model_type == "generic_offline" or "whisper" in model_name:
        return "whisper"

    if model_type:
        return model_type
    return "unknown"


# ============================================================
# StreamSession
# ============================================================

# ---- 合并时的标点规则（2026-10-22）----
# 句末/句中标点：命中这些结尾时不再补逗号
_JOIN_PUNCT = "，。！？、；：,.!?;:…—）)》」』】"


def join_pieces(buf: str, piece: str, gap_ms: float) -> str:
    """把新分句并入已有缓冲。

    规则：
      * gap < 200ms  → 直接拼（词被切断的情况，不插标点）
      * gap >= 200ms → 补一个逗号（若缓冲末尾已有标点、或新句以标点开头，则不补）
    """
    if not buf:
        return piece
    if not piece:
        return buf
    if gap_ms < 200:
        return buf + piece
    if piece[0] in _JOIN_PUNCT or buf.rstrip()[-1:] in _JOIN_PUNCT:
        return buf + piece
    return buf + "，" + piece


# ---- 能量判据（2026-10-22 批 2b）----
_SILENCE_DBFS = -45.0     # 低于这个电平视为静音


def chunk_dbfs(chunk) -> float:
    """一块 PCM(int16) 的分贝值；空块返回 -120。"""
    try:
        import numpy as np

        a = np.asarray(chunk).astype(np.float32)
        if a.size == 0:
            return -120.0
        rms = float(np.sqrt(np.mean(a * a)))
        if rms <= 1e-6:
            return -120.0
        import math

        return 20.0 * math.log10(max(rms, 1e-6) / 32768.0)
    except Exception:
        return -120.0


def should_flush(silence_ms: float, elapsed_ms: float,
                 gap_ms: float, by_energy: bool) -> bool:
    """是否该把缓冲作为一句 final 发出去。

    by_energy=True：看"连续静音多久"（说话中的短停顿不会断句）
    by_energy=False：退回旧行为（看距上一句 final 多久）
    """
    if gap_ms <= 0:
        return False
    if by_energy:
        return silence_ms >= gap_ms
    return elapsed_ms >= gap_ms


class StreamSession:
    """一个流式识别会话（含 Audio SER + 声纹识别）

    线程模型：
        [采集线程]
            → _on_audio(audio)
                ├─ 累积 utterance 缓冲（供声纹用）
                ├─ engine.feed → ASR 事件
                │     └─ final → 提取声纹 → _broadcast_asr(带 speaker + source)
                └─ hooks → SER worker.submit(audio)
                              │
                              ▼
                        [AsyncAudioAffect 工作线程]
                            → latest_vector

        [SER Poll 线程]（本类启动）
            → 定期查 worker.latest() → 发现新 seq → _broadcast_raw
    """

    def __init__(self, engine: StreamEngine, capture, session_id: str,
                 source: str, model: str, language: str = "auto",
                 device_id: Optional[int] = None,
                 speaker_cfg=None,
                 merge_gap_ms: float = 500,
                 hotwords_enable: bool = True,
                 segment_by_energy: bool = True,
                 vad_cfg=None):
        self.engine = engine
        self.capture = capture
        self.session_id = session_id
        self.source = source          # 音频源（mic / system）
        self.model = model
        self.language = language
        self.device_id = device_id

        self.running = False
        self._subscribers: list = []
        self._lock = threading.Lock()
        self._last_text = ""

        # ---- 事件 source 标识（一次确定，多次使用）----
        # 与 self.source（音频源 mic/system）不同：
        #   self.source         = 音频采集源
        #   self._event_source  = ASR 事件来源（x-asr / paraformer / ...）
        self._event_source = _detect_source_from_engine(engine)

        # ---- 音频 hook 列表（Audio SER 注册进来）----
        self._hooks: list = []

        # ---- Audio SER worker 引用 ----
        self.ser_worker = None

        # ---- SER 事件推送线程 ----
        self._stop = threading.Event()
        self._ser_poll_thread: Optional[threading.Thread] = None
        self._last_ser_seq = 0

        # ---- 声纹桥接（惰性获取）----
        self._speaker_cfg = speaker_cfg
        self._speaker_bridge = None

        # ---- 当前 utterance 的音频累积（供声纹用）----
        self._utterance_chunks: list[np.ndarray] = []
        self._utterance_len = 0
        self._max_utterance_samples = int(
            (speaker_cfg.max_utterance_sec if speaker_cfg else 30.0) * 16000
        )

        # ---- 分句拼接（相邻 final 间隔 < merge_gap_ms 就合成一句）----
        self._merge_gap = max(0.0, float(merge_gap_ms or 0)) / 1000.0
        self._hotwords_enable = bool(hotwords_enable)

        # ---- 能量判据（批 2b）----
        self._by_energy = bool(segment_by_energy)
        self._silence_ms = 0.0        # 连续静音毫秒
        self._chunk_ms = 100.0        # 采集块时长（在 _on_audio 里按实际校准）
        # ---- 整段识别的「有没有人声」守门（2026-12-04）----
        # whisper 在纯静音上会稳定编出 "(音乐)/(字幕)/(笑)" 这类舞台提示，
        # 光靠文本过滤挡不全（同一句能连出几十条，把真话挤出队列，还让意图
        # 整理器把垃圾拼成一句话去占 LLM）。所以这里要求：这段缓冲里至少要有
        # 一块被判成「有人在说话」，否则整段丢掉、根本不送识别。
        self._utt_chunks = 0          # 这段缓冲累计块数
        self._utt_speech = 0          # 其中判成说话的块数
        self._silence_drops = 0       # 一共丢掉几段纯静音缓冲（诊断用）

        # ---- 说话检测（2026-12-03）：有模型就按人声判，没有就按音量 ----
        self._gate = None
        try:
            from ..vad import build_gate
            import os as _os

            self._gate = build_gate(
                vad_cfg, base_dir=_os.path.dirname(_os.path.dirname(
                    _os.path.dirname(_os.path.abspath(__file__)))))
        except Exception as _e:
            print(f"[VAD] 初始化失败，按音量判断：{type(_e).__name__}: {_e}")
        self._merge_buf = ""
        self._merge_speaker = None
        self._merge_seq = 0
        self._merge_parts = 0
        self._merge_last_ts = 0.0
        self._merge_lock = threading.Lock()
        self._merge_thread: Optional[threading.Thread] = None

        # ---- 整段模式（Whisper 等）：静音后整段识别 ----
        self._flush_pool = None          # 单线程池，懒建
        self._flush_busy = False         # 正在识别时不再排队
        self._flush_lock = threading.Lock()
        self._result_lock = threading.Lock()  # _last_text 去重（两个线程都会用）

        print(f"{_ts()} [StreamSession] event source = {self._event_source} "
              f"(model={model}, type={getattr(engine, 'model_type', '?')})")

    # ========================================================
    # Hook 管理
    # ========================================================

    def add_hook(self, fn):
        """注册音频 hook。每块音频都会被调用（在采集消费线程里）。"""
        self._hooks.append(fn)
        print(f"{_ts()} [StreamSession] 已注册 hook: "
              f"{getattr(fn, '__name__', 'anonymous')} "
              f"(当前 {len(self._hooks)} 个)")

    def attach_ser_worker(self, worker):
        """
        挂载 SER worker，并启动推送线程。
        推送线程会定期查 worker.latest()，发现新 seq 就广播。
        """
        self.ser_worker = worker
        if self._ser_poll_thread is not None and self._ser_poll_thread.is_alive():
            return
        self._ser_poll_thread = threading.Thread(
            target=self._ser_poll_loop, daemon=True, name="SER-Poll",
        )
        self._ser_poll_thread.start()
        print(f"{_ts()} [StreamSession] SER 推送线程已启动")

    # ========================================================
    # 生命周期
    # ========================================================

    def start(self):
        # 护栏：同一条会话只允许一路采集，重复 start 会双倍喂音频（叠字）
        if getattr(self, "_capture_started", False) and self.running:
            print(f"{_ts()} [Stream] 采集已在运行，跳过重复启动")
            return True
        ok = self.capture.start(self._on_audio)
        self.running = ok
        if ok:
            self._capture_started = True
        if ok and self._merge_gap > 0 and self._merge_thread is None:
            self._merge_thread = threading.Thread(
                target=self._merge_loop, name="ASR-Merge", daemon=True)
            self._merge_thread.start()
            mode = "低能量≥%dms 断句" % int(self._merge_gap * 1000) \
                if self._by_energy else "间隔<%dms 合并" % int(self._merge_gap * 1000)
            print(f"{_ts()} [StreamSession] 分句拼接已启用：{mode}")
        return ok

    def stop(self):
        # 1. 先发停止信号（让 SER poll / 拼接线程退出）
        self._stop.set()

        # 1.5 把还压在拼接缓冲里的分句发出去，别丢最后半句
        try:
            self._flush_merge(force=True)
        except Exception as e:
            print(f"{_ts()} [StreamSession] 冲刷拼接缓冲异常: {e}")

        # 2. 停采集（不再产生新音频，hook 不再被调）
        self.capture.stop()
        self.running = False

        # 3. 停 SER worker
        if self.ser_worker is not None:
            try:
                self.ser_worker.stop()
            except Exception as e:
                print(f"{_ts()} [StreamSession] SER worker stop 异常: {e}")

        # 4. 等 SER poll 线程退出
        if self._ser_poll_thread is not None:
            self._ser_poll_thread.join(timeout=2)

        # 5. 清空 utterance 缓冲
        self._utterance_chunks = []
        self._utterance_len = 0

        # 6. 停整段识别线程池（Whisper 模式）
        if self._flush_pool is not None:
            try:
                self._flush_pool.shutdown(wait=False)
            except Exception as e:
                print(f"{_ts()} [StreamSession] 整段线程池关闭异常: {e}")
            self._flush_pool = None

    # ========================================================
    # 参数对比（决定是否需要重建会话）
    # ========================================================

    def matches(self, model: str, language: str, source: str,
                device_id: Optional[int]) -> bool:
        """判断当前会话是否与请求参数一致"""
        return (
            self.model == model
            and self.language == language
            and self.source == source
            and self.device_id == device_id
        )

    # ========================================================
    # 音频回调（采集消费线程）
    # ========================================================

    def _on_audio(self, audio):
        # ---- 0. 音频响度打印（诊断用）----
        _maybe_print_audio_level(audio)

        # ---- 0b. 静音跟踪（批 2b）：连续静音多久 ----
        # 2026-12-03 起优先用说话检测模型；模型不可用时退回音量阈值。
        try:
            if self._gate is not None:
                speech = self._gate.is_speech(audio)
            else:
                speech = chunk_dbfs(audio) >= _SILENCE_DBFS
            self._utt_chunks += 1
            if speech:
                self._utt_speech += 1
            if not speech:
                try:
                    n = int(getattr(audio, "size", 0) or 0)
                except Exception:
                    n = 0
                if n:
                    self._chunk_ms = n / 16000.0 * 1000.0
                self._silence_ms += self._chunk_ms
            else:
                self._silence_ms = 0.0
        except Exception:
            pass

        # ---- 1. 累积当前 utterance 的音频（用于声纹）----
        if self._speaker_cfg is not None and self._speaker_cfg.enable:
            self._utterance_chunks.append(audio)
            self._utterance_len += len(audio)
            # 上限保护：超过 max_utterance_sec 就丢最老的
            while self._utterance_len > self._max_utterance_samples:
                dropped = self._utterance_chunks.pop(0)
                self._utterance_len -= len(dropped)

        # ---- 2. ASR 原有逻辑 ----
        result = self.engine.feed(audio)
        if result is not None:
            self._handle_result(result)

        # ---- 2b. 整段模式（Whisper）：静音够久就把这一段送去识别 ----
        self._maybe_flush_silence()

        # ---- 3. 通知 hooks（Audio SER）----
        # hook 内部只做 put_nowait，微秒级，不会阻塞采集
        for fn in self._hooks:
            try:
                fn(audio)
            except Exception as e:
                # hook 异常绝不能打断采集循环
                print(f"{_ts()} [StreamSession] hook 异常: "
                      f"{type(e).__name__}: {e}")

    # ========================================================
    # 分句拼接
    # ========================================================

    # ========================================================
    # 识别结果处理（采集线程 / 整段识别线程共用）
    # ========================================================

    def _handle_result(self, result: StreamResult):
        """广播一条识别结果。

        采集线程（流式 / 离线窗口）和整段识别线程都会走到这里，所以
        _last_text 的去重判断要加锁；其余逻辑跟原来完全一致。
        """
        with self._result_lock:
            if result.text == self._last_text and not result.is_final:
                return
            self._last_text = result.text

        # ---- 声纹：只在 final 时提取 ----
        speaker_info = None
        if (result.is_final
                and self._speaker_cfg is not None
                and self._speaker_cfg.enable):
            speaker_info = self._extract_speaker_info()

        # final 先压进拼接缓冲（间隔够短就合成一句），partial 直接发
        if result.is_final and self._merge_gap > 0:
            self._buffer_final(result, speaker_info)
        else:
            self._broadcast_asr(result, speaker_info=speaker_info)

    # ========================================================
    # 整段模式（Whisper）：静音后整段识别
    # ========================================================

    # 静音多久算「一句说完了」；太短会把换气切开，太长则反应慢
    FLUSH_SILENCE_MS = 500.0
    # 这段音频短于这个秒数就不识别（避免把咳嗽/键盘声送去识别）
    FLUSH_MIN_SEC = 0.8

    def _maybe_flush_silence(self):
        """整段模式的引擎不按固定窗口切句；这里靠「连续静音」判定一句说完。

        - 只对 engine.SILENCE_FLUSH_TYPES 里的类型生效（流式模型完全不受影响）
        - 单线程池：正在识别时不再排队，音频继续留在引擎缓冲里
        """
        if getattr(self.engine, "model_type", "") not in \
                getattr(self.engine, "SILENCE_FLUSH_TYPES", set()):
            return
        if self._silence_ms < self.FLUSH_SILENCE_MS:
            return
        try:
            buffered = float(self.engine.buffer_seconds)
        except Exception:
            return
        if buffered < self.FLUSH_MIN_SEC:
            return

        with self._flush_lock:
            if self._flush_busy:
                return
            # 静音幻听守门：这段缓冲里一块人声都没有 → 丢掉缓冲，不送识别。
            if self._utt_chunks and self._utt_speech == 0:
                try:
                    self.engine.take_audio()
                except Exception:
                    pass
                self._utt_chunks = 0
                self._utt_speech = 0
                self._silence_drops += 1
                if self._silence_drops == 1 or self._silence_drops % 30 == 0:
                    print(f"{_ts()} [StreamSession] 纯静音缓冲已丢弃 "
                          f"{self._silence_drops} 段（不送识别，防 whisper 幻听）")
                return
            audio = self.engine.take_audio()
            self._utt_chunks = 0
            self._utt_speech = 0
            if audio is None:
                return
            self._flush_busy = True

        try:
            if self._flush_pool is None:
                from concurrent.futures import ThreadPoolExecutor
                self._flush_pool = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="ASR-Flush")
            self._flush_pool.submit(self._flush_worker, audio)
        except Exception as e:
            with self._flush_lock:
                self._flush_busy = False
            print(f"{_ts()} [StreamSession] 整段识别提交失败: "
                  f"{type(e).__name__}: {e}")

    def _flush_worker(self, audio):
        """后台线程：整段识别 → 结果走与流式完全相同的广播路径"""
        try:
            result = self.engine.infer_audio(audio)
            if result is not None:
                self._handle_result(result)
        except Exception as e:
            print(f"{_ts()} [StreamSession] 整段识别失败: "
                  f"{type(e).__name__}: {e}")
        finally:
            with self._flush_lock:
                self._flush_busy = False

    def _apply_textfix(self, text: str) -> str:
        """对 final 文本做热词同音纠错（方案 A：在 ASR 内部、发出之前）。

        任何异常都退回原文，绝不影响识别链路。
        """
        if not text or not self._hotwords_enable:
            return text
        try:
            from stream import textfix

            fixed, changes = textfix.correct(text)
            if changes:
                pairs = "；".join(f"{a}→{b}" for a, b in changes[:4])
                print(f"{_ts()} [ASR]   [纠错] {pairs}")
            return fixed
        except Exception as e:
            print(f"{_ts()} [ASR]   纠错异常: {type(e).__name__}: {e}")
            return text

    def _buffer_final(self, result: StreamResult,
                      speaker_info: Optional[dict] = None):
        """把一句 final 压进缓冲：短时间内再来一句就拼在一起。"""
        piece = (result.text or "").strip()
        if not piece:
            return
        with self._merge_lock:
            now = time.time()
            gap_ms = ((now - self._merge_last_ts) * 1000.0
                      if self._merge_buf and self._merge_last_ts else 0.0)
            self._merge_buf = join_pieces(self._merge_buf, piece, gap_ms)
            self._merge_speaker = speaker_info
            self._merge_seq = result.seq
            self._merge_last_ts = now
            self._merge_parts += 1
            total = len(self._merge_buf)
        print(f"{_ts()} [ASR]   [暂存] 收下「{piece[:20]}」→ 已攒 {total} 字"
              f"（{int(self._merge_gap * 1000)}ms 内还有就继续拼）")

    def _merge_loop(self):
        """后台线程：超过拼接窗口没有新句子，就把缓冲区作为一句 final 发出去。"""
        while not self._stop.is_set():
            time.sleep(0.05)
            try:
                self._flush_merge(force=False)
            except Exception as e:
                print(f"{_ts()} [StreamSession] 拼接异常: {type(e).__name__}: {e}")

    def _flush_merge(self, force: bool = False):
        with self._merge_lock:
            if not self._merge_buf:
                return
            if not force:
                elapsed_ms = (time.time() - self._merge_last_ts) * 1000.0
                if not should_flush(self._silence_ms, elapsed_ms,
                                    self._merge_gap * 1000.0, self._by_energy):
                    return
            text = self._apply_textfix(self._merge_buf)
            speaker = self._merge_speaker
            seq = self._merge_seq
            parts = self._merge_parts
            self._merge_buf = ""
            self._merge_speaker = None
            self._merge_parts = 0

        event = {
            "type": "final",
            "text": text,
            "is_final": True,
            "seq": seq,
            "timestamp": time.time(),
            "session_id": self.session_id,
            "language": self.language,
            "source": self._event_source,
            "merged_parts": parts,       # 由几句拼起来的（1 = 没拼）
        }
        if speaker is not None:
            event["speaker"] = speaker
        print(f"{_ts()} [ASR]   [final] #{seq}  {text[:60]}"
              + (f"  （{parts} 句拼接）" if parts > 1 else ""))
        self._broadcast_raw(event)

    # ========================================================
    # 声纹提取（final 触发）
    # ========================================================

    def _extract_speaker_info(self) -> Optional[dict]:
        """从当前累积的 utterance 音频提取声纹信息"""
        if self._utterance_len == 0:
            return None

        try:
            audio = np.concatenate(self._utterance_chunks)
        except Exception as e:
            print(f"{_ts()} [StreamSession] utterance 拼接异常: {e}")
            self._utterance_chunks = []
            self._utterance_len = 0
            return None

        # 清空缓冲（不管成功失败都要清）
        self._utterance_chunks = []
        self._utterance_len = 0

        try:
            # 惰性获取 bridge（单例，线程安全）
            if self._speaker_bridge is None:
                from ..speaker_bridge import get_bridge
                self._speaker_bridge = get_bridge(self._speaker_cfg)

            return self._speaker_bridge.identify(audio)
        except Exception as e:
            print(f"{_ts()} [StreamSession] 声纹提取异常: "
                  f"{type(e).__name__}: {e}")
            return None

    # ========================================================
    # SER 事件推送线程
    # ========================================================

    def _ser_poll_loop(self):
        """定期查 SER worker 的最新向量，发现新 seq 就广播

        同时广播两类事件：
          - audio_affect：情绪 + 事件 + 文本
          - final：ASR 转写文本（source="sensevoice"）
        """
        while not self._stop.is_set():
            time.sleep(_SER_POLL_INTERVAL)

            if self.ser_worker is None:
                continue

            try:
                v = self.ser_worker.latest()
            except Exception as e:
                print(f"{_ts()} [StreamSession] SER latest 异常: {e}")
                continue

            if v is None or v.is_empty():
                continue
            if v.seq == self._last_ser_seq:
                continue

            self._last_ser_seq = v.seq

            # ---- 服务端日志：广播 SER 事件 ----
            text_short = v.text[:30] if v.text else ""
            print(f"{_ts()} [SER]    #{v.seq}  "
                  f"emo={v.dominant_emotion}  "
                  f"v={v.valence:+.2f} a={v.arousal:.2f}  "
                  f"events={','.join(v.active_events()) or '-'}  "
                  f'text="{text_short}"')

            # ---- 1. audio_affect 事件（情绪 + 文本）----
            try:
                event = v.to_event(extra={
                    "session_id": self.session_id,
                    "source": "sensevoice",
                })
                self._broadcast_raw(event)
            except Exception as e:
                print(f"{_ts()} [StreamSession] SER 事件构造异常: {e}")
                continue

            # ---- 2. final 事件（ASR 转写，只有文本时发）----
            # SER（SenseVoice）是**情绪那一路**，不是主识别：它每 2 秒就把「最近
            # 1.5~5 秒」的音频再识别一遍，只认中英、还常常听成碎片。
            # 2026-12-04 修：原来只在整段模式（Whisper）下屏蔽它的文本，于是切到
            # nemotron 流式后，"不对吧。/ 怎。/ 慈悲而呢慈悲。" 这些 SER 碎片全被
            # 当成用户提问发了出去，把真正那句话挤掉（还会顺带把 LLM 槽占满）。
            # 现在：除非本会话的识别引擎就是 sensevoice，否则一律不广播它的文本。
            text = (v.text or "").strip()
            if text and self._event_source != "sensevoice":
                print(f"{_ts()} [SER]    只取情绪，不广播它的文本"
                      f"（主识别是 {self._event_source}：\"{text[:20]}\"）")
                text = ""
            if text:
                try:
                    asr_event = {
                        "type": "final",
                        "text": text,
                        "is_final": True,
                        "seq": v.seq,
                        "timestamp": event["timestamp"],
                        "session_id": self.session_id,
                        "language": self.language,
                        "source": "sensevoice",   # ← SenseVoice 独立一路
                    }
                    self._broadcast_raw(asr_event)
                except Exception as e:
                    print(f"{_ts()} [StreamSession] ASR 事件构造异常: {e}")

    # ========================================================
    # 广播
    # ========================================================

    def _broadcast_asr(self, result: StreamResult,
                       speaker_info: Optional[dict] = None):
        """广播 ASR partial / final 事件（final 可带 speaker 信息）

        source 字段来自 self._event_source（启动时按引擎派生）：
            x-asr / nemotron / paraformer / transducer / ...
        """
        # ---- 服务端日志 ----
        tag = "final" if result.is_final else "part "
        text_short = result.text[:40] if result.text else ""

        speaker_tag = ""
        if speaker_info and speaker_info.get("speaker"):
            sim = speaker_info.get("similarity", 0.0)
            confident = speaker_info.get("is_confident", False)
            mark = "" if confident else "?"
            speaker_tag = f"  speaker={speaker_info['speaker']}{mark}({sim:.2f})"

        print(f"{_ts()} [ASR]   [{tag}] #{result.seq}  "
              f"{text_short}{speaker_tag}")

        event_text = (self._apply_textfix(result.text)
                      if result.is_final else result.text)
        event = {
            "type": "partial" if not result.is_final else "final",
            "text": event_text,
            "is_final": result.is_final,
            "seq": result.seq,
            "timestamp": result.timestamp,
            "session_id": self.session_id,
            "language": self.language,
            "source": self._event_source,   # ← 新增：x-asr / paraformer / ...
        }
        if speaker_info is not None:
            event["speaker"] = speaker_info

        self._broadcast_raw(event)

    def _broadcast_raw(self, event: dict):
        """把预构造的事件推给所有订阅者"""
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                pass

    # ========================================================
    # 订阅管理
    # ========================================================

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @property
    def hook_count(self) -> int:
        return len(self._hooks)


# ============================================================
# 全局状态
# ============================================================

_session: Optional[StreamSession] = None
_lock = threading.Lock()


def get_session() -> Optional[StreamSession]:
    return _session


# ============================================================
# 默认麦克风解析
# ============================================================

# 与 StreamConfig.mic_device_name 的默认值保持一致
MIC_NAME_HINT = "麦克风阵列"


def _system_default_input() -> Optional[int]:
    """取 Windows 当前默认输入设备，反查成 sounddevice 的设备索引。"""
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
        dflt = sd.query_devices(kind="input")
    except Exception:
        return None
    try:
        name = str(dflt.get("name", "")).strip().lower()
        api = str(hostapis[dflt["hostapi"]]["name"])
    except Exception:
        return None
    if not name:
        return None
    # 同名的可能有多个（MME/DirectSound/WASAPI），优先沿用系统默认那条的 API
    fallback = None
    for i, d in enumerate(devices):
        if d.get("max_input_channels", 0) <= 0:
            continue
        if str(d.get("name", "")).strip().lower() != name:
            continue
        try:
            d_api = str(hostapis[d["hostapi"]]["name"])
        except Exception:
            d_api = ""
        if d_api == api:
            return i
        if fallback is None and "MME" in d_api:
            fallback = i
    return fallback


def resolve_default_mic(name_hint: str = MIC_NAME_HINT) -> Optional[int]:
    """挑默认麦克风：**先跟随系统默认输入设备**，再退回按名字匹配。

    用户把 Windows 默认输入切成蓝牙耳机时，这里就会跟着用蓝牙，
    而不是死守配置里的名字（2026-10-22 踩过：选了蓝牙，程序仍开内置阵列）。
    """
    try:
        import sounddevice as sd
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return _system_default_input()

    hint = (name_hint or "").strip().lower()
    if not hint:
        # 没配名字 → 跟随系统默认
        return _system_default_input()

    candidates: list[tuple[int, int]] = []
    for i, d in enumerate(devices):
        if d.get("max_input_channels", 0) <= 0:
            continue
        if hint not in str(d.get("name", "")).lower():
            continue
        api = ""
        try:
            api = str(hostapis[d["hostapi"]]["name"])
        except Exception:
            pass
        score = 2 if "MME" in api else (1 if "DirectSound" in api else 0)
        candidates.append((score, i))

    if not candidates:
        # 配置里的名字在本机找不到（换了麦克风/换了机器）→ 跟随系统默认
        return _system_default_input()
    candidates.sort(key=lambda x: (-x[0], x[1]))
    return candidates[0][1]


def start_session(cfg: StreamConfig, source: str = "mic",
                  device_id: Optional[int] = None,
                  model: Optional[str] = None,
                  language: Optional[str] = None,
                  phone_url: Optional[str] = None) -> StreamSession:
    """启动一个流式识别会话（含 Audio SER + 声纹）

    如果已有会话但参数不同（model / language / source / device_id），
    会先停掉旧会话再重建——避免"切语言不生效"的问题。
    """
    global _session

    with _lock:
        # ---- 1. 参数覆盖 ----
        if model:
            cfg.model = model
        if language:
            cfg.language = language
            if cfg.sync_language_to_ser:
                cfg.ser.language = language

        resolved_lang = cfg.resolve_language()

        # ---- 1.5 没指定设备就用"按名字解析出来的默认麦克风" ----
        if device_id is None and source == "mic":
            hinted = getattr(cfg, "mic_device_name", MIC_NAME_HINT)
            device_id = resolve_default_mic(hinted)
            if device_id is not None:
                print(f"{_ts()} [Stream] 默认麦克风按名字命中: "
                      f"device={device_id}（{hinted}）")
            else:
                print(f"{_ts()} [Stream] 没找到名字含「{hinted}」的设备，"
                      f"退回系统默认输入设备")

        # ---- 2. 已有会话：判断是否复用 ----
        if _session is not None and _session.running:
            if _session.matches(cfg.model, resolved_lang, source, device_id):
                print(f"{_ts()} [Stream] 复用现有会话: {_session.session_id}")
                return _session

            # 参数不同 → 停旧建新
            print(f"{_ts()} [Stream] 参数变化，重建会话:")
            if _session.model != cfg.model:
                print(f"        model:  {_session.model} → {cfg.model}")
            if _session.language != resolved_lang:
                print(f"        lang:   {_session.language} → {resolved_lang}")
            if _session.source != source:
                print(f"        source: {_session.source} → {source}")
            if _session.device_id != device_id:
                print(f"        device: {_session.device_id} → {device_id}")
            _session.stop()
            _session = None

        # ---- 3. ASR 引擎 ----
        engine = StreamEngine(cfg)

        # ---- 4. 音频采集 ----
        if source == "phone":
            capture = PhoneCapture(
                sample_rate=cfg.sample_rate,
                chunk_ms=cfg.chunk_ms,
                url=phone_url,
            )
        elif source == "system":
            capture = LoopbackCapture(
                sample_rate=cfg.sample_rate,
                chunk_ms=cfg.chunk_ms,
                device_index=device_id,
            )
        else:
            capture = MicCapture(
                sample_rate=cfg.sample_rate,
                chunk_ms=cfg.chunk_ms,
                device=device_id,
            )

        # ---- 5. 创建会话 ----
        session_id = uuid.uuid4().hex[:12]
        _session = StreamSession(
            engine, capture, session_id, source, cfg.model,
            language=resolved_lang,
            device_id=device_id,
            speaker_cfg=cfg.speaker,        # ← 声纹配置
            hotwords_enable=getattr(cfg, "hotwords_enable", True),
            segment_by_energy=getattr(cfg, "segment_by_energy", True),
            merge_gap_ms=(cfg.resolved_merge_gap_ms()
                          if hasattr(cfg, "resolved_merge_gap_ms")
                          else getattr(cfg, "merge_gap_ms", 500)),  # ← 断句档位
            vad_cfg=cfg,                                     # ← 说话检测配置
        )

        # ---- 6. Audio SER（在采集启动前注册 hook）----
        if cfg.ser.enable:
            _init_ser(_session, cfg)

        # ---- 7. 启动采集（刚停旧会话时设备可能还没释放，自动重试两次）----
        started = _session.start()
        for attempt in range(2):
            if started:
                break
            print(f"{_ts()} [Stream] 采集启动失败（设备可能还没释放），"
                  f"1.5s 后重试 {attempt + 1}/2")
            time.sleep(1.5)
            # 关键：先把旧采集器彻底停掉，否则它稍后自己连上 →
            # 两路音频同时喂给识别器 → 每个字被听两遍（"你你好好"就是这么来的）
            try:
                if _session.capture is not None:
                    _session.capture.stop()
                    print(f"{_ts()} [Stream] 已停掉上一次采集器，避免双路喂音频")
            except Exception as e:
                print(f"{_ts()} [Stream] 停旧采集器出错（忽略）: {e}")
            try:
                if source == "phone":
                    capture = PhoneCapture(
                        sample_rate=cfg.sample_rate,
                        chunk_ms=cfg.chunk_ms,
                        url=phone_url,
                    )
                elif source == "system":
                    capture = LoopbackCapture(
                        sample_rate=cfg.sample_rate,
                        chunk_ms=cfg.chunk_ms,
                        device_index=device_id,
                    )
                else:
                    capture = MicCapture(
                        sample_rate=cfg.sample_rate,
                        chunk_ms=cfg.chunk_ms,
                        device=device_id,
                    )
                _session.capture = capture
            except Exception as e:
                print(f"{_ts()} [Stream] 重建采集器失败: {e}")
                continue
            started = _session.start()

        if not started:
            # 采集启动失败，清理 SER worker
            if _session.ser_worker is not None:
                try:
                    _session.ser_worker.stop()
                except Exception:
                    pass
            _session = None
            raise RuntimeError("采集启动失败")

        print(f"{_ts()} [Stream] 会话已启动: {session_id} "
              f"({source}, lang={resolved_lang})")
        return _session


def _init_ser(session: StreamSession, cfg: StreamConfig):
    """初始化 Audio SER 并挂到 session 上（失败不影响主流程）

    注意导入路径：
        affect 是 ASR/ 下的顶层包（与 stream/ 平级），不是 stream.affect
        所以用绝对导入 `from affect.hooks import ...`
    """
    try:
        from affect.hooks import build_ser_pipeline

        worker, hook = build_ser_pipeline(
            model_dir=str(cfg.ser.resolve_model_dir()),
            sample_rate=cfg.sample_rate,
            min_duration_sec=cfg.ser.min_duration_sec,
            max_duration_sec=cfg.ser.max_duration_sec,
            interval_sec=cfg.ser.interval_sec,
            num_threads=cfg.ser.num_threads,
            language=cfg.ser.resolve_language(),
            enabled=True,
        )

        if worker is None or hook is None:
            print(f"{_ts()} [Stream] Audio SER 构建失败，跳过")
            return

        session.add_hook(hook)
        session.attach_ser_worker(worker)
        print(f"{_ts()} [Stream] Audio SER 已挂载 "
              f"(model_dir={cfg.ser.resolve_model_dir()}, "
              f"lang={cfg.ser.resolve_language()})")

    except Exception as e:
        print(f"{_ts()} [Stream] Audio SER 初始化失败: "
              f"{type(e).__name__}: {e}")


def stop_session() -> bool:
    global _session
    with _lock:
        if _session is None:
            return False
        _session.stop()
        _session = None
        print(f"{_ts()} [Stream] 会话已停止")
        return True


def get_uptime() -> float:
    """服务已运行秒数"""
    return time.time() - _start_time