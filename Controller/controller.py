#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Controller —— 家庭助手控制器

功能：
    P0 最小闭环 + WebUI 统一监控 + 双路 ASR 去重 + LLM 集成

LLM 集成说明：
    - 通过 HTTP 调 llama-server（OpenAI 兼容 /v1/chat/completions）
    - Controller 运行在 snn_env，LLM 服务运行在主机 Python，环境隔离
    - 支持视觉 LLM 模式（--vision-llm）：启动时通知 CV 服务
      禁用 YOLO / annotator / affect，释放显存给视觉模型
    - 人脸识别始终保留（构建"谁在说话"提示词的基础）

双路 ASR 去重说明：
    Paraformer（旧）和 SenseVoice 各自输出 final。
    现在默认流式引擎是 X-ASR（transducer），它的 final 语义最完整。
    优先级：x-asr(3) > nemotron(2) > sensevoice(1) > paraformer(0)
"""
from __future__ import annotations

from collections import deque
import threading
import time
import unicodedata
import webbrowser
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import requests

from .event_bus import EventBus
from .sse_client import SSESubscriber
from .state import WorldState
from .context_builder import ContextBuilder
from .webui import WebUIServer
from .llm_client import LLMClient, LLMConfig
from .vision_capture import VisionCapture


# ============================================================
# 配置
# ============================================================

REGISTRATION_MODES = ("manual", "visitor", "auto")


# P2 短句过滤门槛：按有效字数计算（用户拍板 = 2）
MIN_TEXT_LEN_FOR_LLM = 2

# 语气词白名单（2026-10-22）：单独说这些词时当作"用户在听/在回应"，
# 不进 LLM、不播报；1.5 秒内若紧跟下一句，则拼到那句前面。
FILLER_WORDS = {
    "嗯", "嗯嗯", "啊", "哦", "哦哦", "噢", "唉", "欸",
    "好", "好好", "行", "对", "对对", "是",
}
_FILLER_STRIP = "，。！？、；：,.!?;:…～~ "


@dataclass
class ControllerConfig:
    """控制器配置"""

    # ---- 上游事件 URL ----
    cv_events_url: str = "http://127.0.0.1:8100/events"
    asr_events_url: str = "http://127.0.0.1:8201/events"

    # ---- 服务启用开关 ----
    enable_cv: bool = True
    enable_asr: bool = True
    # 2026-12-04：没有任何输入源时默认 10 秒后退出；单测 /api/solo/* 时置 True 留活
    keep_alive_no_source: bool = False

    # ---- 去重 ----
    face_dedup_sec: float = 5.0
    affect_dedup: bool = True
    affect_dedup_sec: float = 5.0
    trigger_min_interval: float = 1.0

    # 双路 ASR 去重窗口
    llm_dedup_window: float = 3.0

    # ---- 注册模式 ----
    registration_mode: str = "manual"
    stranger_pool_enabled: bool = False
    stranger_retention_days: int = 30

    # ---- 隐私 ----
    privacy_encryption: bool = False
    privacy_audit_log: bool = False

    # ---- WebUI ----
    webui_enabled: bool = True
    webui_host: str = "127.0.0.1"
    webui_port: int = 8095
    webui_open_browser: bool = True

    # ---- LLM 集成 ----
    llm_enabled: bool = True
    llm_base_url: str = "http://127.0.0.1:8080"
    llm_model: str = ""
    llm_api_key: str = ""          # 外部 API 密钥（本地后端留空）
    llm_external: bool = False     # True=外部后端（不启动本地模型）
    llm_vision_mode: bool = False
    llm_vision_auto: bool = True
    # 手机网关：默认空/False，绝不改变没给 --phone-url 时的行为
    phone_brief_url: str = ""
    phone_vision: bool = False
    # 手机网关面板地址（正常就是 8099；留空用默认）
    phone_snapshot_url: str = ""
    llm_max_tokens: int = 120
    llm_stream: bool = True        # 打字路径流式上屏（--no-stream 可关）
    intent_enabled: bool = True    # 语音输入先用小模型把碎句整理成一句
    intent_window_sec: float = 6.0     # 只取最近这么多秒的识别片段
    intent_max_chars: int = 120        # 整理结果超过这个长度就当失败（回退原文）
    voice_hold_sec: float = 0.7    # 说完等这么久再处理（防止一句话被切成两段）
    voice_merge_gap_sec: float = 1.5   # 这之内又来一句就拼成一句
    llm_context_turns: int = 10    # 保留最近几轮对话（0 = 不保留）
    llm_context_ttl_sec: float = 300.0   # 超过这个秒数的旧对话自动作废          # 语音回答用：约 25-30 汉字，TTS 才不会等太久

    # TTS 预热前的等待秒数（启动高峰过去再加载，避免和 CV/ASR 抢 CPU）
    tts_warmup_delay: float = 10.0
    llm_temperature: float = 0.7
    llm_timeout: float = 60.0

    # ---- P2: 短句过滤 + LLM 就绪等待 ----
    min_text_len: int = MIN_TEXT_LEN_FOR_LLM
    llm_ready_timeout: float = 60.0
    llm_async: bool = True

    # ---- LLM 忙时把 CV 表情分析降频（错峰）----
    affect_throttle: bool = True
    affect_throttle_interval: float = 10.0

    # ---- 语气词应答通道（2026-10-22）----
    filler_enabled: bool = True
    filler_buffer_sec: float = 1.5

    # ---- TTS 播报 ----
    tts_enabled: bool = True
    tts_voice: str = "Xiaoyu"
    tts_python: str = ""
    tts_root: str = ""
    tts_worker: str = ""           # 留空 = TTSConfig 默认（MOSS worker）；换引擎时指到别的
    tts_ignore_tail_sec: float = 0.8
    tts_device: str = ""           # 发声设备（留空=自动挑真实声卡，跳过 Steam 虚拟设备）
    tts_play: bool = True

    def __post_init__(self):
        if self.registration_mode not in REGISTRATION_MODES:
            raise ValueError(
                f"registration_mode 必须是 {REGISTRATION_MODES} 之一"
            )


# ============================================================
# 源优先级（双路 ASR 去重用）
# ============================================================
#
# 数值越大越优先；3 秒窗口内高优先级到达时替换低优先级。
#
# 各源特性：
#   x-asr       —— X-ASR / Zipformer transducer，长句 + 标点 + 语义最完整
#   whisper     —— Whisper 整段模式（多语种·自动判语言），一句完整、无碎片
#   nemotron    —— Nemotron 3.5 多语言流式，transducer，也支持长句
#   sensevoice  —— SenseVoice 离线窗口，短句、带情绪标签
#   paraformer  —— Paraformer 流式（旧默认），无标点、碎片多
#
_SOURCE_PRIORITY = {
    "x-asr":      3,
    # Whisper 整段模式：本身中文/意语都认，且不会像 sensevoice 那样出碎片，
    # 给 3 分——和 x-asr 同级，免得被 SER 的 sensevoice 文本（1 分）顶掉。
    "whisper":    3,
    "nemotron":   2,
    "sensevoice": 1,
    "paraformer": 0,
    "":           0,
}


# ============================================================
# 时间戳
# ============================================================

SELF_WORDS = ("那是我", "这是我", "是我本人", "就是我", "本人就是我")

def _is_self_statement(text: str) -> bool:
    """用户是否在说"画面里那个人是我"。用于临时把未识别的人当本人。"""
    s = (text or "").strip()
    if not s or len(s) > 12:
        return False
    return any(w in s for w in SELF_WORDS)


def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _effective_len(text: str) -> int:
    """按 Unicode 字母/数字类字符统计有效字数。

    标点、空白、符号（含全角标点）都不计入。
    """
    if not text:
        return 0
    return sum(1 for ch in text
               if unicodedata.category(ch)[0] in ("L", "N"))


# ============================================================
# 事件路由
# ============================================================

def cv_event_router(event: dict) -> Optional[str]:
    t = event.get("type")
    return "cv_frame" if t == "frame" else None


def asr_event_router(event: dict) -> Optional[str]:
    t = event.get("type")
    if t == "partial":
        return "asr_partial"
    if t == "final":
        return "asr_final"
    if t == "audio_affect":
        return "audio_affect"
    return None


# ============================================================
# Controller
# ============================================================

class Controller:

    def __init__(self, cfg: Optional[ControllerConfig] = None):
        self.cfg = cfg or ControllerConfig()

        # ---- 核心组件 ----
        self.bus = EventBus()
        self.subscribers: list[SSESubscriber] = []
        self.state = WorldState()

        # 语气词缓冲（1.5 秒内来下一句就拼上去）
        self._filler_buf = ""
        self._filler_timer = None
        self._filler_lock = threading.Lock()
        self.builder = ContextBuilder()

        # ---- 陌生人提醒（WebUI 在 TTS 之前构造，回调运行时才读 self.tts）----
        self._notices = deque(maxlen=20)
        self._notice_seq = 0
        self._notice_lock = threading.Lock()
        self._speak_lock = threading.Lock()
        self._last_speak_ts = 0.0

        # ---- WebUI ----
        self.webui: Optional[WebUIServer] = None
        if self.cfg.webui_enabled:
            self.webui = WebUIServer(
                host=self.cfg.webui_host,
                port=self.cfg.webui_port,
                controller_cfg=self.cfg,
                on_user_text=self.handle_user_text,
                on_history=self._history_snapshot,
                on_clear_history=self._history_clear,
                on_speak=self._webui_speak,
                on_notice=self._webui_notice,
                on_notices=self._webui_notices,
            )

        # ---- TTS 播报（可选；缺 env-ai 环境时自动降级为不播）----
        self.tts = None
        if self.cfg.tts_enabled:
            try:
                from .output.tts_client import TTSClient, TTSConfig
                tts_cfg = TTSConfig(
                    enabled=True,
                    voice=self.cfg.tts_voice,
                    ignore_tail_sec=self.cfg.tts_ignore_tail_sec,
                    play=self.cfg.tts_play,
                )
                if self.cfg.tts_python:
                    tts_cfg.python = self.cfg.tts_python
                if self.cfg.tts_root:
                    tts_cfg.tts_root = self.cfg.tts_root
                if getattr(self.cfg, "tts_worker", ""):
                    tts_cfg.worker_script = self.cfg.tts_worker
                # 发声设备写进 TTS 配置（TTSClient 不接这个参数）
                tts_cfg.output_device = self.cfg.tts_device or ""
                self.tts = TTSClient(tts_cfg)
            except Exception as e:
                print(f"{_ts()} [Controller] TTS 初始化失败（不影响其它功能）: "
                      f"{type(e).__name__}: {e}")
                self.tts = None

        # ---- LLM 客户端（可选）----
        self.llm_client: Optional[LLMClient] = None
        self.vision_capture: Optional[VisionCapture] = None
        self.llm_caps: dict = {}

        if self.cfg.llm_enabled:
            llm_cfg = LLMConfig(
                base_url=self.cfg.llm_base_url,
                model=self.cfg.llm_model,
                timeout=self.cfg.llm_timeout,
                max_tokens=self.cfg.llm_max_tokens,
                temperature=self.cfg.llm_temperature,
                vision_mode=self.cfg.llm_vision_mode,
                api_key=self.cfg.llm_api_key,
                external=self.cfg.llm_external,
                # 外部思考模型会把额度全用在思考上（实测正文空），默认让它别思考
                reasoning_effort=("none" if self.cfg.llm_external else ""),
            )
            self.llm_client = LLMClient(llm_cfg)

            # 视觉模式：从 WebUI 代理端口抓 CV 原始帧
            if self.cfg.llm_vision_mode:
                self.vision_capture = self._make_vision_capture()

        # ---- 去重状态 ----
        self._face_last_seen: dict[str, float] = {}
        self._face_lock = threading.Lock()
        self._last_emotion: str = ""
        self._last_affect_ts: float = 0.0

        # ---- 触发节流 ----
        self._last_trigger_ts: float = 0.0
        self._trigger_lock = threading.Lock()

        # ---- 双路 ASR 去重 ----
        self._last_final_text: str = ""
        self._last_final_source: str = ""
        self._main_asr_ts: float = 0.0        # 主 ASR（x-asr/nemotron）最近一次出现
        self._last_final_ts: float = 0.0
        self._final_lock = threading.Lock()

        # ---- LLM 异步派发（单 worker，忙时丢弃，不排队）----
        self._llm_dispatch_lock = threading.Lock()
        self._llm_busy = False
        # 用户说"那是我"后的 60 秒内，场景里不再喊陌生人
        self._self_confirmed_until = 0.0
        # 语音待处理队列：播报中说的话不再丢，攒起来等播完再答
        self._voice_pending: dict = {"text": "", "event": None, "last_ts": 0.0, "due_ts": 0.0}
        self._voice_lock = threading.Lock()
        # 最近几段识别结果（给意图整理器用）：[(ts, text), ...]
        self._recent_frags: list = []
        self._voice_drain_thread: Optional[threading.Thread] = None
        self._shutdown = threading.Event()
        # 手机那边的背景结论（网关在线时每 10 秒刷新；离线时保持空串）
        self._phone_brief = ""
        self._phone_brief_lock = threading.Lock()
        self._phone_brief_thread: Optional[threading.Thread] = None
        # 最近几轮对话（只放内存，不落盘）：[{"role","text","ts"}]
        self._history: list[dict] = []
        self._history_lock = threading.Lock()
        self._llm_thread: Optional[threading.Thread] = None

        # ---- 统计 ----
        self.stats = {
            "cv_frame": 0,
            "asr_partial": 0,
            "asr_final": 0,
            "asr_final_dedup": 0,
            "audio_affect": 0,
            "llm_prompts": 0,
            "llm_calls": 0,
            "llm_responses": 0,
            "llm_failures": 0,
            "llm_skipped_short": 0,
            "llm_skipped_busy": 0,
            "tts_ignored_voice": 0,
            "typed_inputs": 0,
        }

        self._register_handlers()
        self._ensure_phone_brief_thread()

    # ========================================================
    # 手机网关背景（A 线）
    # ========================================================

    def _ensure_phone_brief_thread(self):
        """只在给了 phone_brief_url 时起线程；默认空 = 完全不动原有行为。"""
        if not str(getattr(self.cfg, "phone_brief_url", "") or "").strip():
            return
        th = self._phone_brief_thread
        if th is not None and th.is_alive():
            return
        self._phone_brief_thread = threading.Thread(
            target=self._phone_brief_loop, name="Phone-Brief", daemon=True)
        self._phone_brief_thread.start()

    def _phone_brief_loop(self):
        import requests as _requests
        url = str(self.cfg.phone_brief_url or "").strip()
        fail = 0
        while not self._shutdown.is_set():
            try:
                r = _requests.get(url, timeout=3.0)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                data = r.json() or {}
                text = str(data.get("text") or "").strip()
                with self._phone_brief_lock:
                    old = self._phone_brief
                    self._phone_brief = text
                if text != old:
                    if text:
                        print(f"{_ts()} [手机] 背景已更新：{text[:80]}")
                    else:
                        print(f"{_ts()} [手机] 网关暂无识别结论")
                fail = 0
            except Exception as e:
                fail += 1
                if fail == 1 or fail % 20 == 0:
                    print(f"{_ts()} [手机] 取背景失败（网关离线？）："
                          f"{type(e).__name__}: {e}")
                if fail >= 2:
                    with self._phone_brief_lock:
                        self._phone_brief = ""
            self._shutdown.wait(10.0)

    def _make_vision_capture(self):
        extra = []
        if bool(getattr(self.cfg, "phone_vision", False)):
            url = str(getattr(self.cfg, "phone_snapshot_url", "") or "").strip()
            if not url:
                url = "http://127.0.0.1:8099/snapshot.jpg"
            extra.append(url)
        return VisionCapture(
            proxy_base=f"http://{self.cfg.webui_host}:{self.cfg.webui_port}",
            cache_sec=0.5,
            timeout=3.0,
            extra_urls=extra,
            extra_cache_sec=1.0,
            # USB 手机接入：独立参数（不改 extra_urls），优先级最高
            attach_url=(f"http://{self.cfg.webui_host}:{self.cfg.webui_port}"
                        f"/api/attach/camera.jpg"),
        )

    # ========================================================
    # 统一事件分发
    # ========================================================

    def _dispatch(self, event_type: str, event: dict):
        """SSESubscriber 的 on_event 回调"""
        if self.webui is not None:
            try:
                self.webui.broadcast(event_type, event)
            except Exception as e:
                print(f"{_ts()} [Controller] WebUI 广播异常: {e}")
        self.bus.emit(event_type, event)

    # ========================================================
    # Handler 注册
    # ========================================================

    def _register_handlers(self):

        @self.bus.on("cv_frame")
        def on_cv_frame(event: dict):
            self.stats["cv_frame"] += 1
            try:
                self.state.update_from_cv(event)
            except Exception as e:
                print(f"{_ts()} [Controller] state.update_from_cv 异常: {e}")

            faces = event.get("faces", [])
            known = [f for f in faces if f.get("is_known")]
            for f in known:
                name = f.get("name", "?")
                sim = f.get("similarity", 0.0)
                if self._should_print_face(name):
                    print(f"{_ts()} [CV]    看到 {name}  (sim={sim:.2f})")

        @self.bus.on("asr_partial")
        def on_asr_partial(event: dict):
            self.stats["asr_partial"] += 1

        @self.bus.on("asr_final")
        def on_asr_final(event: dict):
            self.stats["asr_final"] += 1
            text = event.get("text", "")
            src = event.get("source", "")
            src_tag = f"[{src}] " if src else ""
            if text:
                print(f"{_ts()} [ASR]   [完整] {src_tag}{text}")

            # 主 ASR 出现过就记一笔（用来取消 sensevoice 的发言权）
            if _SOURCE_PRIORITY.get(src, 0) >= 2:
                self._main_asr_ts = time.time()

            try:
                self.state.update_from_asr_final(event)
            except Exception as e:
                print(f"{_ts()} [Controller] state.update_from_asr_final 异常: {e}")

            # SenseVoice 是 SER 的短窗识别，文本碎（实测「果。」「你祈祷。」）；
            # 有主 ASR 在用时它只贡献情绪，不再冒充用户发言触发 LLM。
            if (src == "sensevoice"
                    and time.time() - getattr(self, "_main_asr_ts", 0.0) < 60.0):
                return

            self._on_user_utterance(event)

        @self.bus.on("audio_affect")
        def on_audio_affect(event: dict):
            self.stats["audio_affect"] += 1
            try:
                self.state.update_from_audio_affect(event)
            except Exception as e:
                print(f"{_ts()} [Controller] state.update_from_audio_affect 异常: {e}")

            if not self._should_print_affect(event):
                return

            emo = event.get("emotion", "?")
            v = event.get("valence", 0.0)
            a = event.get("arousal", 0.0)
            d = event.get("dominance", 0.5)
            inten = event.get("intensity", 0.0)
            events = event.get("events", [])
            evt_str = ",".join(events) if events else "-"
            text = event.get("text", "")
            text_short = (text[:30] + "...") if len(text) > 30 else text

            print(f"{_ts()} [SER]   {emo:<9s}  "
                  f"v={v:+.2f} a={a:.2f} d={d:.2f} int={inten:.2f}  "
                  f"events={evt_str}  text=\"{text_short}\"")

    # ========================================================
    # 去重 / 节流
    # ========================================================

    def _should_print_face(self, name: str) -> bool:
        now = time.time()
        with self._face_lock:
            last = self._face_last_seen.get(name, 0.0)
            if now - last < self.cfg.face_dedup_sec:
                return False
            self._face_last_seen[name] = now
            return True

    def _should_print_affect(self, event: dict) -> bool:
        if not self.cfg.affect_dedup:
            return True
        emo = event.get("emotion", "?")
        now = time.time()
        if (emo == self._last_emotion
                and now - self._last_affect_ts < self.cfg.affect_dedup_sec):
            return False
        self._last_emotion = emo
        self._last_affect_ts = now
        return True

    def _should_trigger(self) -> bool:
        """触发节流（最小间隔控制）；只读，不写状态。"""
        now = time.time()
        with self._trigger_lock:
            return (now - self._last_trigger_ts >=
                    self.cfg.trigger_min_interval)

    def _commit_trigger(self):
        """提交一次已经通过节流判断的触发时间。"""
        now = time.time()
        with self._trigger_lock:
            self._last_trigger_ts = now

    # ========================================================
    # 双路 ASR 去重
    # ========================================================

    def _should_trigger_llm(self, event: dict) -> bool:
        """
        双路 ASR 去重逻辑（只读，不写状态）。

        3 秒窗口内按源优先级合并，避免一次说话触发两次 LLM。

        源优先级（_SOURCE_PRIORITY）：
            x-asr(3) > nemotron(2) > sensevoice(1) > paraformer(0)

        典型场景：
            - X-ASR 到达后，SenseVoice 又来 → 丢弃 SenseVoice
            - SenseVoice 先到（短句），X-ASR 后来（长句）→ X-ASR 替换
        """
        source = event.get("source") or "paraformer"
        now = time.time()
        window = self.cfg.llm_dedup_window

        with self._final_lock:
            last_age = now - self._last_final_ts if self._last_final_ts else 999.0

            # ---- 时间窗口外：直接触发 ----
            if last_age > window:
                return True

            # ---- 时间窗口内：比较源优先级 ----
            last_prio = _SOURCE_PRIORITY.get(self._last_final_source, 0)
            cur_prio = _SOURCE_PRIORITY.get(source, 0)
            # 低优先级 / 同源 → 丢弃
            return cur_prio > last_prio

    def _commit_trigger_llm(self, event: dict):
        """提交一次已经通过去重判断的 final 状态。"""
        text = event.get("text", "").strip()
        source = event.get("source") or "paraformer"
        now = time.time()
        window = self.cfg.llm_dedup_window

        with self._final_lock:
            last_age = now - self._last_final_ts if self._last_final_ts else 999.0
            last_prio = _SOURCE_PRIORITY.get(self._last_final_source, 0)
            cur_prio = _SOURCE_PRIORITY.get(source, 0)
            if last_age <= window and cur_prio > last_prio:
                print(f"{_ts()} [Controller] 双路去重: "
                      f"{self._last_final_source} → {source}（替换）")
            self._last_final_text = text
            self._last_final_source = source
            self._last_final_ts = now

    # ========================================================
    # 触发点：用户说话时 → LLM
    # ========================================================

    # ========================================================
    # 语气词应答通道（2026-10-22）
    # ========================================================

    def _is_filler(self, text: str) -> bool:
        """是否只是语气词/应答词（去掉标点后逐字比对）。"""
        t = "".join(ch for ch in (text or "") if ch not in _FILLER_STRIP)
        return bool(t) and t in FILLER_WORDS

    def _buffer_filler(self, text: str) -> None:
        """把语气词压进缓冲；超时没等到下一句，就当作"在听"信号。"""
        with self._filler_lock:
            piece = text.strip()
            self._filler_buf = (piece if not self._filler_buf
                                else self._filler_buf + "，" + piece)
            if self._filler_timer is not None:
                self._filler_timer.cancel()
            self._filler_timer = threading.Timer(
                float(self.cfg.filler_buffer_sec), self._flush_filler)
            self._filler_timer.daemon = True
            self._filler_timer.start()
        print(f'{_ts()} [ASR]   语气词暂存: "{piece}"'
              f'（{self.cfg.filler_buffer_sec}s 内还有就拼上）')

    def _take_filler(self) -> str:
        """取出并清空缓冲（取消超时定时器）。"""
        with self._filler_lock:
            buf, self._filler_buf = self._filler_buf, ""
            if self._filler_timer is not None:
                self._filler_timer.cancel()
                self._filler_timer = None
        return buf

    def _flush_filler(self) -> None:
        """超时：只广播"应答信号"，不进 LLM、不播报。"""
        buf = self._take_filler()
        if not buf:
            return
        self.stats["filler_signals"] = self.stats.get("filler_signals", 0) + 1
        print(f'{_ts()} [ASR]   应答信号（不进 LLM）: "{buf}"'
              f' [累计 {self.stats["filler_signals"]}]')
        if self.webui is not None:
            try:
                self.webui.broadcast("user_filler",
                                     {"text": buf, "ts": time.time()})
            except Exception:
                pass

    def _on_user_utterance(self, event: dict):
        """语音入口：先进待处理队列（可合并、可等播报结束），再交给 _handle_utterance。"""
        text = (event.get("text") or "").strip()
        if not text:
            return
        # 合并窗口 = 0：不做排队/合并，直接处理（夹具与排障用）
        if float(getattr(self.cfg, "voice_hold_sec", 0.0) or 0.0) <= 0:
            self._handle_utterance(event)
            return

        now = time.time()
        with self._voice_lock:
            self._recent_frags.append((now, text))
            keep = float(getattr(self.cfg, "intent_window_sec", 6.0) or 6.0)
            self._recent_frags = [(ts, s) for ts, s in self._recent_frags
                                  if now - ts <= keep][-6:]
        speaking = bool(self.tts is not None and self.tts.recently_speaking())
        with self._voice_lock:
            p = self._voice_pending
            gap = now - float(p.get("last_ts") or 0.0)
            if p.get("text") and gap <= max(self.cfg.voice_merge_gap_sec, 0.1):
                p["text"] = p["text"] + "，" + text      # 一句话被切成两段：拼回去
            else:
                p["text"] = text
            p["event"] = dict(event, text=p["text"])
            p["last_ts"] = now
            p["due_ts"] = now + max(self.cfg.voice_hold_sec, 0.0)
            merged = p["text"]
        if speaking:
            self.stats["tts_ignored_voice"] += 1
            print(f'{_ts()} [TTS]   播报中先记下（不再丢弃）: "{merged[:24]}" '
                  f'[累计 {self.stats["tts_ignored_voice"]}]')
        else:
            print(f'{_ts()} [ASR]   排队中（{self.cfg.voice_hold_sec:.1f}s 内还有就拼上）: '
                  f'"{merged[:24]}"')

    def _voice_drain_loop(self):
        """每 250ms 看一次：攒够了、没在播报、LLM 空闲 → 真正处理。"""
        while not self._shutdown.is_set():
            time.sleep(0.25)
            try:
                with self._voice_lock:
                    p = self._voice_pending
                    text = (p.get("text") or "").strip()
                    if not text or time.time() < float(p.get("due_ts") or 0):
                        continue
                    if self.tts is not None and self.tts.recently_speaking():
                        continue                      # 还在播，等它说完
                    if self._llm_busy:
                        continue
                    # 节流没过：留在队列里等下一轮，别把话丢了
                    if not self._should_trigger():
                        continue
                    ev = p.get("event") or {"text": text}
                    p["text"] = ""
                    p["event"] = None
                    p["last_ts"] = 0.0
                    p["due_ts"] = 0.0
                # 双路去重没过（同一句刚答过）→ 直接丢，避免重复回答
                if not self._should_trigger_llm(dict(ev, text=text)):
                    print(f'{_ts()} [ASR]   队列里这句是重复的，丢掉: "{text[:24]}"')
                    continue
                print(f'{_ts()} [ASR]   开始处理: "{text[:30]}"')
                self._handle_utterance(dict(ev, text=text))
            except Exception as e:
                print(f"{_ts()} [ASR]   队列处理异常: {type(e).__name__}: {e}")

    def _normalize_intent(self, text: str) -> str:
        """把最近几段识别结果交给小模型拼成一句；失败就返回原文。"""
        if not getattr(self.cfg, "intent_enabled", False):
            return text
        if self.llm_client is None:
            return text
        now = time.time()
        keep = float(getattr(self.cfg, "intent_window_sec", 6.0) or 6.0)
        with self._voice_lock:
            frags = [s for ts, s in self._recent_frags if now - ts <= keep]
        if text and (not frags or frags[-1] != text):
            frags.append(text)
        if not frags:
            return text
        try:
            from .intent import normalize_intent
        except Exception:
            from intent import normalize_intent       # 直接跑脚本时
        out, sec, used = normalize_intent(
            self.llm_client, frags,
            max_chars=int(getattr(self.cfg, "intent_max_chars", 120)))
        if used and out:
            if out != text:
                print(f'{_ts()} [意图] {len(frags)} 段 → "{out[:34]}"（{sec:.2f}s）')
            with self._voice_lock:      # 整理成功后清掉旧片段，避免下一句重复带上
                self._recent_frags = [(now, out)]
            return out
        return text

    def _handle_utterance(self, event: dict):
        """用户说完一句话时触发。

        流程：
            1. 双路去重 + 节流
            2. ContextBuilder 组装 prompt
            3. 广播 prompt（WebUI 预览）
            4. 若 llm_enabled：调用 LLM
               4a. 视觉模式下：抓 CV 快照，base64 编码
               4b. 调 LLMClient.chat()
            5. 打印回应 + 广播
        """
        # ---- 安全网：辅助源（sensevoice 短窗碎句）不得顶替主 ASR 的话 ----
        _src = (event or {}).get("source") or ""
        if (_src == "sensevoice"
                and time.time() - getattr(self, "_main_asr_ts", 0.0) < 60.0):
            print(f'{_ts()} [ASR]   辅助源暂无发言权，忽略: "'
                  + (event.get("text") or "")[:18] + '"')
            return

        # ---- 安全网：若处理时又在播报（助手听见自己），放回队列而不是丢掉 ----
        if self.tts is not None and self.tts.recently_speaking():
            show = (event.get("text", "") or "").strip()[:24]
            text = (event.get("text") or "").strip()
            if text:
                with self._voice_lock:
                    p = self._voice_pending
                    p["text"] = (p["text"] + "，" + text) if p.get("text") else text
                    p["event"] = dict(event, text=p["text"])
                    p["last_ts"] = time.time()
                    p["due_ts"] = time.time() + 0.5
            print(f'{_ts()} [TTS]   又碰上播报，放回队列: "{show}"')
            return

        # ---- 语气词应答通道（2026-10-22）----
        # 单独说"嗯/啊/好/对"→ 缓冲：1.5s 内来下一句就拼上，否则只当"在听"信号
        if getattr(self.cfg, "filler_enabled", True):
            _raw = (event.get("text") or "").strip()
            if _raw and self._is_filler(_raw):
                self._buffer_filler(_raw)
                return
            _pending = self._take_filler()
            if _pending and _raw:
                _merged = _pending + "，" + _raw
                event = dict(event, text=_merged)
                print(f'{_ts()} [ASR]   语气词并入本句: "{_merged}"')

        # ---- P2 短句过滤（在去重之前，避免污染去重状态）----
        raw_text = event.get("text", "")
        eff_len = _effective_len(raw_text)
        if eff_len < self.cfg.min_text_len:
            self.stats["llm_skipped_short"] += 1
            print(f'{_ts()} [LLM]   短句跳过: "{raw_text}" '
                  f'({eff_len}<{self.cfg.min_text_len}) '
                  f'[累计 {self.stats["llm_skipped_short"]}]')
            return

        # ---- 先判断节流，再判断去重（两关都过才提交状态）----
        if not self._should_trigger():
            return

        # ---- 去重 ----
        if not self._should_trigger_llm(event):
            self.stats["asr_final_dedup"] += 1
            return

        # 两关都通过后统一提交，避免被拒句子污染任一窗口
        self._commit_trigger_llm(event)
        self._commit_trigger()

        # ---- 组装 prompt ----
        # 语音输入：先把碎句整理成一句再回答（打字输入不走这里）
        event = dict(event, text=self._normalize_intent(event.get("text") or ""))

        snapshot = self.state.snapshot()
        snapshot["phone_brief"] = self._phone_brief
        try:
            messages = self.builder.build(
            snapshot, vision=self.cfg.llm_vision_mode,
            camera=bool(self.cfg.enable_cv),
            self_confirmed=time.time() < self._self_confirmed_until,
            history=self._history_snapshot())
        except Exception as e:
            print(f"{_ts()} [Controller] prompt 组装失败: "
                  f"{type(e).__name__}: {e}")
            return

        self.stats["llm_prompts"] += 1

        # ---- 广播 prompt（WebUI 左侧面板显示）----
        if self.webui is not None:
            try:
                self.webui.broadcast("llm_prompt", {
                    "messages": messages,
                    "ts": time.time(),
                    "vision_mode": self.cfg.llm_vision_mode,
                })
            except Exception as e:
                print(f"{_ts()} [Controller] LLM prompt 广播异常: {e}")

        # ---- 无 LLM：只打印 ----
        if self.llm_client is None:
            self._print_prompt_only(messages)
            return

        # ---- 调 LLM ----
        self._call_llm(messages, text=raw_text)

    # ========================================================
    # LLM 调用
    # ========================================================

    def _print_prompt_only(self, messages: list[dict]):
        """无 LLM 模式：只打印 prompt 到终端"""
        print()
        print("=" * 78)
        print(f"{_ts()} [LLM]   组装好的 prompt "
              f"(#{self.stats['llm_prompts']}) [未调用 LLM]")
        print("-" * 78)
        print(self.builder.format_for_print(messages))
        print("=" * 78)
        print()

    def _call_llm(self, messages: list[dict], text: str = ""):
        """派发 LLM 调用。

        默认单 worker：忙时直接丢弃新句子并计数，不排队。
        --llm-sync 时退回同步调用（保留旧行为 + 就绪等待）。
        """
        if not self.cfg.llm_async:
            self._set_cv_affect_rate(slow=True)
            try:
                self._call_llm_sync(messages, user_text=text)
            finally:
                self._set_cv_affect_rate(slow=False)
            return

        with self._llm_dispatch_lock:
            if self._llm_busy:
                self.stats["llm_skipped_busy"] += 1
                show = (text[:40] + "...") if len(text) > 40 else text
                print(f'{_ts()} [LLM]   跳过（忙）: "{show}" '
                      f'[累计 {self.stats["llm_skipped_busy"]}]')
                return
            self._llm_busy = True
            worker = threading.Thread(
                target=self._llm_worker,
                args=(messages, text),
                name="LLM-Worker",
                daemon=True,
            )
            self._llm_thread = worker
        worker.start()

    def _try_begin_llm(self) -> bool:
        """抢占 LLM 忙标记；已被占用返回 False（语音与打字共用）。"""
        with self._llm_dispatch_lock:
            if self._llm_busy:
                return False
            self._llm_busy = True
            return True

    def _end_llm(self) -> None:
        with self._llm_dispatch_lock:
            self._llm_busy = False

    def _history_snapshot(self) -> list[dict]:
        """取当前有效的历史（先按 TTL 和轮数裁剪）。"""
        turns = max(0, int(getattr(self.cfg, "llm_context_turns", 0) or 0))
        ttl = float(getattr(self.cfg, "llm_context_ttl_sec", 0) or 0)
        if turns <= 0:
            return []
        now = time.time()
        with self._history_lock:
            if ttl > 0:
                self._history = [h for h in self._history
                                 if now - float(h.get("ts", 0)) <= ttl]
            return [{"role": h["role"], "text": h["text"]}
                    for h in self._history[-turns * 2:]]

    def _history_add(self, role: str, text: str) -> None:
        """记一轮（文字裁剪到 200 字，轮数上限由 snapshot 时裁剪）。"""
        txt = (text or "").strip()
        if not txt:
            return
        turns = max(0, int(getattr(self.cfg, "llm_context_turns", 0) or 0))
        if turns <= 0:
            return
        with self._history_lock:
            self._history.append({"role": role, "text": txt[:200], "ts": time.time()})
            self._history = self._history[-turns * 2:]

    def _history_clear(self) -> None:
        with self._history_lock:
            self._history.clear()

    # ---- 播报音色：说话人绑定 → 当前引擎校验 → 回退默认（C2d）----

    def _default_tts_voice(self) -> str:
        """当前 TTS 客户端实际会用的默认音色（用于日志与回退）。"""
        tcfg = getattr(self.tts, "cfg", None) if self.tts is not None else None
        v = getattr(tcfg, "voice", "") if tcfg is not None else ""
        if not v:
            v = getattr(self.cfg, "tts_voice", "") or ""
        return str(v).strip()

    def _current_tts_engine(self, reg: dict) -> str:
        """推断当前播报引擎（不写死清单）。

        先看 TTSClient 实际配置里的 worker / python / tts_root / voice，
        去 config/tts_voices.json 反查是哪台引擎；都认不出时退回
        config/launcher.json 的 tts.engine（与档案页候选同一口径）。
        """
        try:
            engines = (reg or {}).get("engines") or {}
            explicit = str(getattr(self.cfg, "tts_engine", "") or "").strip().lower()
            if explicit and explicit in engines:
                return explicit

            tcfg = getattr(self.tts, "cfg", None) if self.tts is not None else None
            worker = str(getattr(tcfg, "worker_script", "") or "") if tcfg else ""
            worker = worker or str(getattr(self.cfg, "tts_worker", "") or "")
            if not worker:
                try:
                    from .output.tts_client import DEFAULT_WORKER
                    worker = DEFAULT_WORKER
                except Exception:
                    worker = ""
            py = str(getattr(tcfg, "python", "") or "") if tcfg else ""
            py = py or str(getattr(self.cfg, "tts_python", "") or "")
            root = str(getattr(tcfg, "tts_root", "") or "") if tcfg else ""
            root = root or str(getattr(self.cfg, "tts_root", "") or "")
            voice = str(getattr(tcfg, "voice", "") or "") if tcfg else ""
            voice = voice or str(getattr(self.cfg, "tts_voice", "") or "")

            def _norm(p) -> str:
                return str(p or "").strip().replace("/", "\\").rstrip("\\").lower()

            nw = _norm(worker)
            if nw:
                hits = [k for k, e in engines.items()
                        if _norm((e or {}).get("worker")) == nw]
                if len(hits) == 1:
                    return str(hits[0]).strip().lower()
                base = nw.rsplit("\\", 1)[-1]
                if base:
                    hits = [k for k, e in engines.items()
                            if _norm((e or {}).get("worker")).rsplit("\\", 1)[-1] == base]
                    if len(hits) == 1:
                        return str(hits[0]).strip().lower()
            if py or root:
                hits = []
                for k, e in engines.items():
                    e = e or {}
                    if py and _norm(e.get("python")) != _norm(py):
                        continue
                    if root and _norm(e.get("tts_root")) != _norm(root):
                        continue
                    hits.append(k)
                if len(hits) == 1:
                    return str(hits[0]).strip().lower()
            vinfo = ((reg or {}).get("voices") or {}).get(voice)
            if isinstance(vinfo, dict) and vinfo.get("engine"):
                return str(vinfo.get("engine")).strip().lower()
        except Exception:
            pass
        try:
            from profiles.store import current_tts_engine
            return current_tts_engine(reg) or ""
        except Exception:
            return ""

    def _voice_for_current_speaker(self) -> Optional[str]:
        """当前说话人绑定的音色；用不了时返回 None（走默认）并打一条中文日志。

        条件：state 里已认出（is_confident + person_id）+ 档案 voice_binding 非空
        + 该音色属于当前播报引擎且可用。空串 / 未知 / 别引擎 / 没档案 / 查询失败
        全部回退默认，不抛异常。
        """
        try:
            pid = self.state.current_speaker_person_id()
        except Exception:
            pid = None
        if not pid:
            return None

        try:
            from profiles.store import (get_profile_store, load_tts_registry,
                                        voice_binding_problem)
        except Exception as e:
            print(f"{_ts()} [TTS]   读档案/音色模块失败（{type(e).__name__}: {e}）"
                  f" → 回退默认音色")
            return None

        try:
            profile = get_profile_store().get(int(pid))
        except Exception as e:
            print(f"{_ts()} [TTS]   查询说话人档案 #{pid} 失败"
                  f"（{type(e).__name__}: {e}） → 回退默认音色")
            return None
        if not profile:
            print(f"{_ts()} [TTS]   找不到说话人档案 #{pid} → 回退默认音色")
            return None

        name = str(profile.get("display_name") or f"#{pid}")
        vb = str(profile.get("voice_binding") or "").strip()
        if not vb:
            print(f"{_ts()} [TTS]   说话人「{name}」没绑定音色 → 回退默认音色")
            return None

        try:
            reg = load_tts_registry() or {}
            engine = self._current_tts_engine(reg)
            why = voice_binding_problem(vb, engine, reg)
        except Exception as e:
            print(f"{_ts()} [TTS]   校验绑定音色「{vb}」失败"
                  f"（{type(e).__name__}: {e}） → 回退默认音色")
            return None
        if why:
            print(f"{_ts()} [TTS]   说话人「{name}」绑定音色「{vb}」在当前引擎 "
                  f"{engine or '未配置'} 播不了（{why}） → 回退默认音色")
            return None

        print(f"{_ts()} [TTS]   使用说话人「{name}」绑定的音色：{vb}")
        return vb

    def _speak_response(self, response: str) -> int:
        """播报一句 LLM 回复：能绑说话人音色就用，否则默认；不抛异常。"""
        tts = self.tts
        if tts is None:
            return 0
        try:
            if not tts.available:
                return 0
        except Exception:
            return 0
        try:
            voice = self._voice_for_current_speaker()
        except Exception as e:
            print(f"{_ts()} [TTS]   选播报音色异常（{type(e).__name__}: {e}）"
                  f" → 回退默认音色")
            voice = None
        try:
            n = int(tts.speak(response, voice=voice))
        except Exception as e:
            print(f"{_ts()} [TTS]   播报失败: {type(e).__name__}: {e}")
            return 0
        if n > 0:
            used = voice or self._default_tts_voice() or "默认"
            print(f"{_ts()} [TTS]   开始播报（{n} 句, voice={used}）")
        return n

    # ---- 陌生人播报 / 提醒（供本机 WebUI 的 /api/speak /api/notice /api/notices 调用）----

    def _webui_speak(self, text: str, source: str = "") -> dict:
        """把陌生人提醒文案交给现有 TTS；正在播报或 3 秒内刚说过 -> busy。"""
        tts = self.tts
        if tts is None:
            return {"ok": False, "error": "语音没启用"}
        try:
            available = bool(tts.available)
        except Exception:
            available = False
        if not available:
            return {"ok": False, "error": "语音不可用"}
        with self._speak_lock:
            now = time.time()
            try:
                speaking = bool(tts.is_speaking)
            except Exception:
                speaking = False
            if speaking or (self._last_speak_ts > 0 and (now - self._last_speak_ts) < 3.0):
                return {"ok": False, "busy": True}
            try:
                n = int(tts.speak(text))
            except Exception as e:
                return {"ok": False, "error": f"语音出错：{type(e).__name__}: {e}"}
            if n <= 0:
                return {"ok": False, "error": "语音引擎没接单"}
            self._last_speak_ts = time.time()
        return {"ok": True, "sentences": n}

    def _webui_notice(self, text: str, source: str = "") -> dict:
        with self._notice_lock:
            self._notice_seq += 1
            nid = self._notice_seq
            self._notices.append({
                "id": nid,
                "ts": round(time.time(), 3),
                "text": str(text or ""),
                "source": str(source or ""),
            })
        return {"ok": True, "id": nid}

    def _webui_notices(self, after=None) -> dict:
        with self._notice_lock:
            items = [dict(x) for x in self._notices]
            latest = int(self._notice_seq)
        if after is None:
            return {"ok": True, "latest_id": latest, "notices": []}
        try:
            floor = int(after)
        except Exception:
            return {"ok": True, "latest_id": latest, "notices": []}
        picked = [x for x in items if int(x.get("id") or 0) > floor]
        picked.sort(key=lambda x: int(x.get("id") or 0))
        return {"ok": True, "latest_id": latest, "notices": picked}

    def _set_cv_affect_rate(self, slow: bool) -> None:
        """LLM 忙时把 CV 表情分析降频（错峰）；失败静默，不影响主流程。"""
        if not getattr(self.cfg, "affect_throttle", True):
            return
        try:
            from urllib.parse import urlsplit

            import requests

            u = urlsplit(self.cfg.cv_events_url)
            base = f"{u.scheme}://{u.netloc}"
            if slow:
                payload = {"mode": "slow",
                           "interval_sec": float(self.cfg.affect_throttle_interval)}
            else:
                payload = {"mode": "restore"}
            requests.post(f"{base}/affect/rate", json=payload, timeout=1.5)
        except Exception:
            pass

    def _llm_worker(self, messages: list[dict], user_text: str = ""):
        """后台 worker：调用同步逻辑，结束后清除忙标记。"""
        try:
            self._set_cv_affect_rate(slow=True)
            self._call_llm_sync(messages, user_text=user_text)
        except Exception as e:
            print(f"{_ts()} [LLM]   worker 异常: "
                  f"{type(e).__name__}: {e}")
        finally:
            self._set_cv_affect_rate(slow=False)
            with self._llm_dispatch_lock:
                self._llm_busy = False
                self._llm_thread = None

    def _call_llm_sync(self, messages: list[dict], user_text: str = ""):
        """同步调用 LLM：先等就绪，再抓图、打印 prompt、请求。

        user_text 必须显式传入——这里没有 event 变量，早先用 event.get("text")
        会 NameError 被吞掉，导致语音轮的对话永远进不了历史。
        """
        self.stats["llm_calls"] += 1

        # ---- 就绪等待（wait_timeout=0 时保持旧行为）----
        wait_timeout = float(self.cfg.llm_ready_timeout)
        if wait_timeout > 0 and not self.llm_client.is_reachable():
            self.stats["llm_failures"] += 1
            print(f"{_ts()} [LLM]   LLM 未启动（连接被拒），跳过 "
                  f"{wait_timeout:.0f}s 等待")
            if self.webui is not None:
                try:
                    self.webui.broadcast("llm_response", {
                        "ok": False, "error": "LLM 未启动", "elapsed": 0.0,
                        "ts": time.time(),
                    })
                except Exception:
                    pass
            print()
            return

        if wait_timeout > 0:
            if not self.llm_client.wait_ready(wait_timeout, interval=1.0):
                self.stats["llm_failures"] += 1
                print(f"{_ts()} [LLM]   等待超时，放弃本次请求")
                if self.webui is not None:
                    self.webui.broadcast("llm_response", {
                        "ok": False,
                        "error": "LLM 未就绪",
                        "elapsed": round(wait_timeout, 2),
                        "ts": time.time(),
                    })
                print()
                return

        # ---- 视觉模式：抓图 ----
        images: list[str] = []
        if self.cfg.llm_vision_mode and self.vision_capture is not None:
            img_b64 = self.vision_capture.grab_b64()
            if img_b64:
                images.append(img_b64)
            else:
                print(f"{_ts()} [LLM]   视觉模式：抓帧失败，回退到纯文本")

        # 视觉模式但没抓到图 → 明确告诉模型"没有画面"，避免它编
        if self.cfg.llm_vision_mode and not images and messages:
            try:
                last = messages[-1]
                if last.get("role") == "user":
                    if isinstance(last.get("content"), str):
                        last["content"] += "\n\n【注意】本次没有摄像头画面（CV 未启用或抓帧失败），不要描述画面内容，也不要猜测镜头里有什么。"
            except Exception:
                pass

        # ---- 打印完整 prompt（在调 LLM 前）----
        print()
        print("=" * 78)
        print(f"{_ts()} [LLM]   组装好的 prompt (#{self.stats['llm_prompts']})"
              + (f"  + {len(images)} 张图" if images else ""))
        print("-" * 78)
        print(self.builder.format_for_print(messages))
        print("=" * 78)

        # ---- 调 LLM ----
        print(f"{_ts()} [LLM]   请求 {self.cfg.llm_base_url} ...")
        t0 = time.time()
        response = self.llm_client.chat(messages, images=images)
        elapsed = time.time() - t0

        # ---- 处理回应 ----
        if response is None:
            self.stats["llm_failures"] += 1
            print(f"{_ts()} [LLM]   未响应（{elapsed:.1f}s）")
            if self.webui is not None:
                self.webui.broadcast("llm_response", {
                    "ok": False,
                    "error": "LLM 未响应",
                    "elapsed": round(elapsed, 2),
                    "ts": time.time(),
                })
            print()
            return

        self.stats["llm_responses"] += 1
        # 记进对话历史（下次提问时带上）——语音路径
        try:
            self._history_add("user", user_text or "")
            self._history_add("assistant", response or "")
            if self.cfg.llm_context_turns > 0:
                print(f"{_ts()} [LLM]   已记入上下文"
                      f"（当前 {len(self._history)} 条，保留 {self.cfg.llm_context_turns} 轮）")
        except Exception as e:
            print(f"{_ts()} [LLM]   记上下文失败: {type(e).__name__}: {e}")

        # 打印回应
        print(f"{_ts()} [LLM]   回应 #{self.stats['llm_responses']} "
              f"（{elapsed:.1f}s）")
        print("-" * 78)
        print(response)
        print("=" * 78)
        print()

        # 广播回应
        if self.webui is not None:
            try:
                self.webui.broadcast("llm_response", {
                    "ok": True,
                    "text": response,
                    "reasoning": getattr(self.llm_client, "last_reasoning", "") or "",
                    "elapsed": round(elapsed, 2),
                    "ts": time.time(),
                })
            except Exception as e:
                print(f"{_ts()} [Controller] LLM 回应广播异常: {e}")

        # 播报（在独立线程里合成+播放，不阻塞事件总线）
        # C2d：认出说话人且绑定音色在当前引擎可播时用 TA 的音色，否则回退默认
        if self.tts is not None and self.tts.available:
            self._speak_response(response)

    # ========================================================
    # TTS 预热
    # ========================================================

    def _tts_warmup(self):
        """后台把语音模型加载好；失败只打日志。"""
        try:
            # 延后 5 秒再预热：避免和 CV/ASR 的模型加载抢 CPU
            # 延迟预热：错开 CV/ASR/LLM 的启动高峰（TTS 加载要 45s，纯 CPU）
            time.sleep(float(getattr(self.cfg, "tts_warmup_delay", 10.0)))
            if self.tts is not None and self.tts.warmup():
                print(f"{_ts()} [TTS]   语音模型已就绪")
                # 立刻空跑一句：MOSS 首次推理要 30 秒左右，先摊掉，
                # 否则用户说的第一句要等半分钟才出声
                if self.tts.prewarm_synth("嗯"):
                    print(f"{_ts()} [TTS]   后台预热一次合成（不播放，让首句更快）")
            else:
                print(f"{_ts()} [TTS]   语音模型未就绪（首次说话时会再试一次）")
        except Exception as e:
            print(f"{_ts()} [TTS]   预热异常: {type(e).__name__}: {e}")

    # ========================================================
    # LLM 能力探测（自动识别多模态）
    # ========================================================

    def _detect_llm_capabilities(self):
        """问 LLM 支不支持视觉；支持就自动切到原生多模态。

        依据 llama.cpp 的 /v1/models：
            architecture.input_modalities = ["text"] 或 ["text", "vision"]
        （加载了 mmproj 才会报 vision）
        """
        if self.llm_client is None:
            return
        caps = self.llm_client.detect_capabilities()
        self.llm_caps = caps
        if not caps.get("ok"):
            print(f"{_ts()} [LLM]   能力探测失败（{caps.get('error')}），按纯文本处理")
            return

        mods = ",".join(caps.get("input_modalities") or []) or "未知"
        print(f"{_ts()} [LLM]   模型输入模态: {mods}")

        if not caps.get("vision"):
            print(f"{_ts()} [LLM]   该模型无视觉能力，按纯文本模式")
            return

        if self.cfg.llm_vision_mode:
            print(f"{_ts()} [LLM]   模型支持视觉（已由 --vision-llm 强制开启）")
            if not getattr(self.cfg, "enable_cv", True):
                print(f"{_ts()} [LLM]   ⚠ 但 CV 未启用：抓不到画面，"
                      f"回答会按纯文本处理，不要期待它描述镜头内容")
            return

        if not self.cfg.llm_vision_auto:
            print(f"{_ts()} [LLM]   模型支持视觉，但已关闭自动启用")
            return

        # 自动进入视觉模式
        self.cfg.llm_vision_mode = True
        self.llm_client.cfg.vision_mode = True
        if self.vision_capture is None:
            self.vision_capture = self._make_vision_capture()
        print(f"{_ts()} [LLM]   检测到视觉能力 → 启用原生多模态"
              f"（提示词只带人脸识别结果，画面由模型自己看）")

    def _start_caps_retry(self):
        """能力探测失败（模型还在加载）时，后台再试几次。

        实测：Controller 比 llama-server 早 ~8 秒起来，探测拿到 HTTP 503 就永久
        按纯文本处理，加载了 mmproj 也用不上视觉。这里补一个有限次重试。
        """
        if not self.cfg.llm_vision_auto and not self.cfg.llm_vision_mode:
            return

        def _worker():
            for i in range(20):
                time.sleep(3.0)
                if self.llm_client is None:
                    return
                caps = self.llm_client.detect_capabilities()
                if caps.get("ok"):
                    print(f"{_ts()} [LLM]   能力探测重试成功"
                          f"（第 {i + 1} 次，模态: "
                          f"{','.join(caps.get('input_modalities') or []) or '未知'}）")
                    self.llm_caps = caps
                    # 支持视觉且还没开 → 走原来的自动启用逻辑
                    if caps.get("vision"):
                        try:
                            self._enable_vision_mode()
                        except Exception as e:
                            print(f"{_ts()} [LLM]   启用视觉模式失败: {e}")
                    return
            print(f"{_ts()} [LLM]   能力探测重试 20 次仍失败，保持纯文本模式")

        th = threading.Thread(target=_worker, name="LLMCapsRetry", daemon=True)
        th.start()

    def _enable_vision_mode(self):
        """把视觉模式打开（自动探测到能力时调用）。"""
        if self.cfg.llm_vision_mode:
            return
        if not self.cfg.llm_vision_auto:
            print(f"{_ts()} [LLM]   模型支持视觉，但已关闭自动启用")
            return
        if not getattr(self.cfg, "enable_cv", True):
            # CV 没开就没有画面；硬开视觉只会让模型凭空描述画面
            print(f"{_ts()} [LLM]   CV 未启用 → 不开启视觉模式"
                  f"（否则模型会凭空描述画面）")
            return
        self.cfg.llm_vision_mode = True
        if self.llm_client is not None:
            self.llm_client.cfg.vision_mode = True
        if self.vision_capture is None:
            self.vision_capture = self._make_vision_capture()
        print(f"{_ts()} [LLM]   检测到视觉能力 → 启用原生多模态"
              f"（提示词只带人脸识别结果，画面由模型自己看）")

    # ========================================================
    # WebUI 打字输入
    # ========================================================

    def handle_user_text(self, text: str) -> dict:
        """把用户打的字 + 预构建 prompt 一起送 LLM，返回回应文本。"""
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "输入为空"}
        if self.llm_client is None:
            return {"ok": False, "error": "未启用 LLM（--no-llm）"}

        t0 = time.time()
        snapshot = self.state.snapshot()
        snapshot["phone_brief"] = self._phone_brief
        try:
            messages = self.builder.build(
                snapshot, user_message=text, vision=self.cfg.llm_vision_mode,
                camera=bool(self.cfg.enable_cv),
                self_confirmed=time.time() < self._self_confirmed_until,
                history=self._history_snapshot())
        except Exception as e:
            return {"ok": False,
                    "error": f"prompt 组装失败: {type(e).__name__}: {e}"}

        # 「那是我 / 这是我 / 是我」→ 60 秒内把镜头里的人当本人，不再喊陌生人
        if _is_self_statement(text):
            self._self_confirmed_until = time.time() + 60.0
            print(f"{_ts()} [LLM]   用户确认画面里是本人（60 秒内不再提示陌生人）")

        self.stats["llm_prompts"] += 1
        self.stats["typed_inputs"] += 1

        if self.webui is not None:
            try:
                self.webui.broadcast("llm_prompt", {
                    "messages": messages,
                    "ts": time.time(),
                    "vision_mode": self.cfg.llm_vision_mode,
                    "source": "typed",
                })
            except Exception as e:
                print(f"{_ts()} [Controller] prompt 广播异常: {e}")

        # 视觉模式：抓一帧一起送
        images: list[str] = []
        if self.cfg.llm_vision_mode and self.vision_capture is not None:
            img_b64 = self.vision_capture.grab_b64()
            if img_b64:
                images.append(img_b64)

        if self.cfg.llm_vision_mode and not images and messages:
            try:
                last = messages[-1]
                if last.get("role") == "user" and isinstance(last.get("content"), str):
                    last["content"] += "\n\n【注意】本次没有摄像头画面（CV 未启用或抓帧失败），不要描述画面内容，也不要猜测镜头里有什么。"
            except Exception:
                pass

        print(f"{_ts()} [LLM]   打字输入: {text[:40]}"
              + (f"（+{len(images)} 张图）" if images else ""))
        # 忙时保护：语音回答进行中就不要并发压 LLM
        if not self._try_begin_llm():
            self.stats["llm_skipped_busy"] = self.stats.get("llm_skipped_busy", 0) + 1
            print(f"{_ts()} [LLM]   打字请求跳过（忙）: {text[:24]}")
            return {"ok": False, "error": "LLM 正忙（上一句还在处理），请稍后再试"}

        self.stats["llm_calls"] += 1
        # 打字输入给更多 token：带思考的模型会把预算先花在 reasoning_content 上
        # 错峰：打字路径不经过 _call_llm_sync，这里单独降频 CV 表情分析
        self._set_cv_affect_rate(slow=True)
        try:
            _max_tok = max(200, int(self.cfg.llm_max_tokens))
            if getattr(self.cfg, "llm_stream", True) and hasattr(self.llm_client, "chat_stream"):
                _last = [0.0]

                def _on_delta(text_now: str, think_now: str):
                    """节流 50ms 推一次，避免刷爆 SSE。"""
                    now = time.time()
                    if now - _last[0] < 0.05:
                        return
                    _last[0] = now
                    if self.webui is None:
                        return
                    try:
                        self.webui.broadcast("llm_delta", {
                            "text": text_now,
                            "reasoning": think_now,
                            "reasoning_len": len(think_now or ""),
                            "ts": now, "source": "typed",
                        })
                    except Exception:
                        pass

                response = self.llm_client.chat_stream(
                    messages, images=images, on_delta=_on_delta,
                    max_tokens=_max_tok)
            else:
                response = self.llm_client.chat(
                    messages, images=images,
                    # 打字路径放宽：能读，不存在 TTS 等待问题
                    max_tokens=_max_tok)
        finally:
            self._set_cv_affect_rate(slow=False)
            self._end_llm()
        elapsed = time.time() - t0

        if response is None:
            self.stats["llm_failures"] += 1
            if self.webui is not None:
                try:
                    self.webui.broadcast("llm_response", {
                        "ok": False, "error": "LLM 未响应",
                        "elapsed": round(elapsed, 2), "ts": time.time(),
                    })
                except Exception:
                    pass
            return {"ok": False, "error": "LLM 未响应",
                    "elapsed": round(elapsed, 2)}

        self.stats["llm_responses"] += 1
        if self.webui is not None:
            try:
                self.webui.broadcast("llm_response", {
                    "ok": True, "text": response,
                    "reasoning": getattr(self.llm_client, "last_reasoning", "") or "",
                    "elapsed": round(elapsed, 2), "ts": time.time(),
                    "source": "typed",
                })
            except Exception:
                pass

        # 记进对话历史（下次提问时带上）
        self._history_add("user", text)
        self._history_add("assistant", response)

        # 打字得到的回应同样播报（与语音路径一致；同样按当前说话人绑音色）
        if self.tts is not None and self.tts.available:
            self._speak_response(response)

        return {"ok": True, "text": response,
                "reasoning": getattr(self.llm_client, "last_reasoning", "") or "",
                "elapsed": round(elapsed, 2),
                "vision": bool(self.cfg.llm_vision_mode)}

    # ========================================================
    # CV 视觉模式通知
    # ========================================================

    def _notify_cv_vision_mode(self, enable: bool):
        """通知 CV 服务切换视觉模式。

        enable=True：
            CV 禁用 YOLO / annotator / affect（保留人脸识别）
        enable=False：
            CV 恢复 affect（YOLO 保持用户手动状态）
        """
        if not self.cfg.enable_cv:
            print(f"{_ts()} [Controller] CV 未启用，跳过 vision-mode 通知")
            return

        # 从 cv_events_url 派生 base
        try:
            p = urlparse(self.cfg.cv_events_url)
            cv_base = f"{p.scheme}://{p.netloc}"
        except Exception:
            cv_base = "http://127.0.0.1:8100"

        endpoint = "enable" if enable else "disable"
        url = f"{cv_base}/vision-mode/{endpoint}"

        print(f"{_ts()} [Controller] 通知 CV 服务 vision-mode/{endpoint} ...")
        try:
            r = requests.post(url, timeout=8)
            if r.status_code == 200:
                data = r.json()
                print(f"{_ts()} [Controller] CV vision-mode: "
                      f"face={data.get('face_enabled')} "
                      f"yolo={data.get('yolo_loaded')} "
                      f"annotator={data.get('annotator_loaded')} "
                      f"affect={data.get('affect_loaded')}")
            else:
                print(f"{_ts()} [Controller] CV vision-mode 失败: "
                      f"HTTP {r.status_code}")
        except Exception as e:
            print(f"{_ts()} [Controller] CV vision-mode 通知异常: "
                  f"{type(e).__name__}: {e}")

    # ========================================================
    # 生命周期
    # ========================================================

    def _wait_for_webui_ready(self, timeout: float = 5.0) -> bool:
        """轮询等待 WebUI 端口就绪"""
        import socket
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with socket.create_connection(
                    (self.cfg.webui_host, self.cfg.webui_port), timeout=0.5,
                ):
                    return True
            except OSError:
                time.sleep(0.2)
        return False

    def start(self):
        # ====================================================
        # 启动横幅
        # ====================================================
        print("=" * 78)
        print(" Controller 启动（P0 + WebUI + 双路 ASR 去重 + LLM）")
        print("=" * 78)
        if self.cfg.enable_cv:
            print(f"  CV  : {self.cfg.cv_events_url}")
        else:
            print(f"  CV  : (未启用)")
        if self.cfg.enable_asr:
            print(f"  ASR : {self.cfg.asr_events_url}")
        else:
            print(f"  ASR : (未启用)")
        if self.cfg.phone_brief_url:
            print(f"  手机: {self.cfg.phone_brief_url}"
                  + ("  [画面优先用手机]" if self.cfg.phone_vision else ""))

        if self.llm_client is not None:
            vision_tag = "  [视觉模式]" if self.cfg.llm_vision_mode else ""
            if self.cfg.llm_external:
                print(f"  LLM : {self.cfg.llm_base_url}{vision_tag}"
                      f"  [外部 API，密钥 {self.llm_client.masked_key()}]")
                print("        注意：语音识别出的文字会发送到该外部服务")
                print("        已请求外部模型关闭思考（reasoning_effort=none）")
            else:
                print(f"  LLM : {self.cfg.llm_base_url}{vision_tag}")
        else:
            print(f"  LLM : (未启用，只打印 prompt)")

        print(f"  注册模式: {self.cfg.registration_mode}")
        print(f"  去重窗口: {self.cfg.llm_dedup_window}s")
        print(f"  最小文本长度: {self.cfg.min_text_len}")
        print(f"  LLM 就绪等待: {self.cfg.llm_ready_timeout}s"
              + ("（异步）" if self.cfg.llm_async else "（同步）"))
        print(f"  源优先级: " + " > ".join(
            f"{k}({v})" for k, v in sorted(
                _SOURCE_PRIORITY.items(),
                key=lambda kv: -kv[1],
            ) if k
        ))
        if self.webui is not None:
            print(f"  WebUI: {self.webui.url}")
        print("=" * 78)
        print()

        # ====================================================
        # LLM 探测（等待最多 8s，受 --llm-ready-timeout 约束）
        # ====================================================
        if self.llm_client is not None:
            try:
                print(f"{_ts()} [Controller] 探测 LLM 服务...")
                probe_t0 = time.time()
                # 默认在启动时最多等 8s；若用户显式把就绪超时设得更短，
                # 启动探测也不应超过该值（便于快速失败/测试）。
                if self.cfg.llm_ready_timeout >= 8.0:
                    ready = self.llm_client.probe(wait_timeout=8.0)
                else:
                    ready = self.llm_client.probe(
                        wait_timeout=max(0.0, float(self.cfg.llm_ready_timeout)))
                waited = time.time() - probe_t0
                if ready:
                    if waited >= 0.5:
                        print(f"{_ts()} [Controller] LLM 服务已就绪"
                              f"（模型可能还在加载的等待已结束，"
                              f"{waited:.1f}s）")
                    else:
                        print(f"{_ts()} [Controller] LLM 服务在线")
                else:
                    print(f"{_ts()} [Controller] 模型可能还在加载，"
                          f"首句触发时会继续等待")

                # ---- 能力探测：模型能不能看图（失败就后台重试，等模型加载完）----
                self._detect_llm_capabilities()
                self._start_caps_retry()
            except KeyboardInterrupt:
                print(f"\n{_ts()} [Controller] 收到中断信号")
                self.stop()
                return

        # ====================================================
        # TTS 预热（后台线程，别阻塞启动，也别让第一句话等一分钟）
        # ====================================================
        if self.tts is not None and self.tts.available:
            print(f"{_ts()} [TTS]   后台预热语音模型（首次约 20-60 秒）...")
            threading.Thread(target=self._tts_warmup, name="TTS-Warmup",
                             daemon=True).start()

        # ====================================================
        # 语音队列线程（播报中说的话攒着，播完/合并后再处理）
        # ====================================================
        self._shutdown.clear()
        self._ensure_phone_brief_thread()
        self._voice_drain_thread = threading.Thread(
            target=self._voice_drain_loop, name="Voice-Queue", daemon=True)
        self._voice_drain_thread.start()
        print(f"{_ts()} [ASR]   语音队列已启动"
              f"（{self.cfg.voice_hold_sec:.1f}s 合并窗口，播报期不丢弃）")

        # ====================================================
        # 启动 WebUI
        # ====================================================
        if self.webui is not None:
            print(f"{_ts()} [Controller] 启动 WebUI...")
            started = self.webui.start()
            if not started:
                # 端口被占（多半是上一个控制器没退）：绝不能装作起来了，否则用户点开的
                # 其实是旧进程 —— 旧上下文、旧配置，看起来就像"新对话带着上次的内容"。
                print(f"{_ts()} [Controller] 本次 WebUI 没起来：{self.webui.error}")
                # 这里看的是"配置里要不要 CV/ASR"（订阅器还没建，别拿 self.subscribers 判）
                if not (self.cfg.enable_cv or self.cfg.enable_asr):
                    print(f"{_ts()} [Controller] 又没有 CV/ASR 输入源，本次直接退出"
                          f"（请先「停止服务」清掉旧控制器）")
                    return
            elif self._wait_for_webui_ready(timeout=5.0):
                print(f"{_ts()} [Controller] WebUI 已就绪: {self.webui.url}")
                if self.cfg.webui_open_browser:
                    threading.Thread(
                        target=lambda: (
                            time.sleep(0.5),
                            webbrowser.open(self.webui.url),
                        ),
                        daemon=True,
                    ).start()
            else:
                print(f"{_ts()} [Controller] WebUI 启动超时")

        # ====================================================
        # 视觉模式：通知 CV 服务
        # ====================================================
        if self.cfg.llm_vision_mode and self.cfg.enable_cv:
            self._notify_cv_vision_mode(enable=True)

        # ====================================================
        # CV 订阅（条件）
        # ====================================================
        if self.cfg.enable_cv:
            cv_sub = SSESubscriber(
                name="CV",
                url=self.cfg.cv_events_url,
                router=cv_event_router,
                on_event=self._dispatch,
            )
            cv_sub.start()
            self.subscribers.append(cv_sub)
        else:
            print(f"{_ts()} [Controller] CV 订阅已禁用（enable_cv=False）")

        # ====================================================
        # ASR 订阅（条件）
        # ====================================================
        if self.cfg.enable_asr:
            asr_sub = SSESubscriber(
                name="ASR",
                url=self.cfg.asr_events_url,
                router=asr_event_router,
                on_event=self._dispatch,
            )
            asr_sub.start()
            self.subscribers.append(asr_sub)
        else:
            print(f"{_ts()} [Controller] ASR 订阅已禁用（enable_asr=False）")

        # ====================================================
        # 至少一路订阅，否则退出
        # ====================================================
        if not self.subscribers:
            if getattr(self.cfg, "keep_alive_no_source", False):
                print(f"{_ts()} [Controller] 没有任何输入源（CV/ASR 都关了），"
                      f"按 --keep-alive 继续待着：WebUI 打字聊天与 /api/solo/* 都还能用")
            else:
                print(f"{_ts()} [Controller] 警告：没有任何订阅器启动")
                print(f"{_ts()} [Controller] Controller 将在 10 秒后退出")
                time.sleep(10)
                return

        # ====================================================
        # 主循环
        # ====================================================
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print(f"\n{_ts()} [Controller] 收到中断信号")
        finally:
            self.stop()

    def _join_subscribers(self):
        """在后台逐个 join 订阅器，避免与 LLM worker 的 5s 超时串行叠加。"""
        for sub in self.subscribers:
            sub.join(timeout=2)

    def stop(self):
        print(f"{_ts()} [Controller] 停止中...")
        try:
            self._shutdown.set()
        except Exception:
            pass

        # 先关闭 CV 视觉模式，避免退出后继续占用视觉资源
        if self.cfg.llm_vision_mode and self.cfg.enable_cv:
            try:
                self._notify_cv_vision_mode(enable=False)
            except Exception as e:
                print(f"{_ts()} [Controller] 关闭 CV 视觉模式失败: "
                      f"{type(e).__name__}: {e}")

        # 停止订阅器；join 放到后台，与 LLM worker 收尾并行
        for sub in self.subscribers:
            sub.stop()
        sub_joiner = None
        if self.subscribers:
            sub_joiner = threading.Thread(
                target=self._join_subscribers,
                daemon=True,
                name="SSE-Joiner",
            )
            sub_joiner.start()

        # 停止 WebUI
        if self.webui is not None:
            self.webui.stop()

        # ---- 取消 LLM 等待并 join worker（避免统计早于回写）----
        if self.llm_client is not None:
            try:
                self.llm_client.cancel_wait()
            except Exception:
                pass
        with self._llm_dispatch_lock:
            worker = self._llm_thread
        if worker is not None and worker.is_alive():
            print(f"{_ts()} [Controller] 等待 LLM worker 退出...")
            worker.join(timeout=5.0)
            if worker.is_alive():
                print(f"{_ts()} [Controller] "
                      f"LLM worker 未在 5s 内退出，继续收尾")

        # 订阅器 join 与 worker join 并行，最多等它自己的 2s 预算结束
        if sub_joiner is not None:
            sub_joiner.join(timeout=3.0)

        # ---- 关闭 TTS（先停播报线程，再杀 worker）----
        if self.tts is not None:
            try:
                self.tts.close()
            except Exception as e:
                print(f"{_ts()} [Controller] TTS 关闭异常: {type(e).__name__}: {e}")

        # ---- 统计 ----
        print()
        print("=" * 78)
        print(" 事件统计")
        print("=" * 78)
        for k, v in self.stats.items():
            print(f"  {k:<20s} {v}")

        # LLM 详细统计
        if self.llm_client is not None:
            print()
            print(" LLM 统计")
            print("-" * 78)
            for k, v in self.llm_client.stats().items():
                print(f"  {k:<20s} {v}")

            if self.vision_capture is not None:
                print()
                print(" 视觉抓帧统计")
                print("-" * 78)
                for k, v in self.vision_capture.stats().items():
                    print(f"  {k:<20s} {v}")

        # TTS 统计
        if self.tts is not None:
            print()
            print(" TTS 统计")
            print("-" * 78)
            for k, v in self.tts.stats_dict().items():
                print(f"  {k:<20s} {v}")

        print("=" * 78)
        print(f"{_ts()} [Controller] 已停止")