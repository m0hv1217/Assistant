#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""TTS 客户端（跑在 snn_env 里）

职责：
    1. 起一个常驻的 TTS worker 进程（用 env-ai 的 python 跑 TTS/tts_worker.py），
       模型只加载一次；
    2. 把 LLM 的回复按句切分，逐句合成、逐句播放（降低首字延迟，但保证全部播完）；
    3. 提供 is_speaking / recently_speaking，供 Controller 在播报期间忽略语音
       （防止 system 内录把助手自己的声音当成用户在说话）。

失败策略：任何环节出问题都只降级为"这次不播"，绝不抛到主流程。
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

MARK = "@@TTS@@ "

# 本机默认路径（可用配置覆盖）
DEFAULT_TTS_PYTHON = r"<ENV_AI>\Scripts\python.exe"
DEFAULT_TTS_ROOT = r"<ENV_AI>\project\TTS"
DEFAULT_WORKER = r"<ASSISTANT_ROOT>\TTS\tts_worker.py"

# 断句符号（中英文都覆盖）
_SPLIT_RE = re.compile(r"(?<=[。！？!?；;…\n])")
_MIN_SENTENCE_CHARS = 6      # 太短的句子并到下一句，避免"嗯。"单独合成


def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


MAX_SENTENCE_CHARS = 40          # 单句上限：超过就切，避免单句合成卡到超时


def _cap_sentence_len(sentences, limit: int = MAX_SENTENCE_CHARS):
    """把过长的句子按标点再切，仍超长就按字数硬切（2026-10-23）。

    实测：视觉模型不听"一句话"约束，一次吐 240 token，整段当一句去合成，
    结果 TTS 120 秒超时、worker 被重启、又冷启 30-60 秒。切成小句即可避免。
    """
    import re as _re

    out = []
    for s in sentences:
        s = (s or "").strip()
        if not s:
            continue
        if len(s) <= limit:
            out.append(s)
            continue
        # 先按逗号/顿号/分号切
        parts = _re.split(r"(?<=[，,、；;：:])", s)
        buf = ""
        for part in parts:
            if len(buf) + len(part) <= limit:
                buf += part
                continue
            if buf:
                out.append(buf.strip())
            buf = part
            while len(buf) > limit:      # 单段仍超长 → 硬切
                out.append(buf[:limit].strip())
                buf = buf[limit:]
        if buf.strip():
            out.append(buf.strip())
    return out


def split_sentences(text: str) -> list[str]:
    """按标点切句；过短的句子并入下一句；整段保留（不截断）。"""
    text = (text or "").strip()
    if not text:
        return []

    raw = [s.strip() for s in _SPLIT_RE.split(text) if s and s.strip()]
    if not raw:
        return []

    # 只把"过短的那一句"并到相邻句里，不能把多句累积成一段
    out: list[str] = []
    for s in raw:
        if out and len(out[-1]) < _MIN_SENTENCE_CHARS:
            out[-1] += s
        else:
            out.append(s)
    if len(out) > 1 and len(out[-1]) < _MIN_SENTENCE_CHARS:
        tail = out.pop()
        out[-1] += tail
    return out


@dataclass
class TTSConfig:
    enabled: bool = True
    voice: str = "Yuewen"
    python: str = DEFAULT_TTS_PYTHON
    tts_root: str = DEFAULT_TTS_ROOT
    worker_script: str = DEFAULT_WORKER
    out_dir: str = ""                       # 空 → Assistant/data/tts
    ignore_tail_sec: float = 0.8            # 播报结束后仍忽略语音的时长
    load_timeout_sec: float = 300.0          # 首次加载模型的最长等待
    sentence_timeout_sec: float = 120.0     # 单句合成超时（本机满载时很慢，放宽）
    max_speak_sec: float = 180.0            # 看门狗：一次播报最多占用"忽略语音"这么久
    play: bool = True                       # False = 只合成不播放（测试用）
    output_device: str = ""                 # 发声设备（留空=自动挑真实声卡，跳过 Steam 虚拟设备）
    keep_files: int = 200                   # wav 保留数量


class TTSClient:
    """常驻 TTS 客户端（线程安全：speak 可被任意线程调用）"""

    def __init__(self, cfg: Optional[TTSConfig] = None):
        self.cfg = cfg or TTSConfig()
        self._out_dir = Path(self.cfg.out_dir) if self.cfg.out_dir else (
            Path(__file__).resolve().parents[2] / "data" / "tts_data" / "cache"
        )

        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()          # 保护 _proc 与请求/应答
        self._q: "queue.Queue[tuple[str, Optional[str]]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

        # worker 的 stdout 由一个专用读线程持续读进队列，
        # 这样"等应答"可以带超时（阻塞式 readline 会让超时形同虚设）
        self._rx: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader: Optional[threading.Thread] = None

        self._speaking = False
        self._prewarm_left = 0      # >0 时下一句只合成不播放（模型冷启预热用）
        self._speaking_since = 0.0
        self._last_end_ts = 0.0
        self._req_id = 0
        self._disabled = False                 # 一旦彻底失败就本次会话停用
        self._restarts = 0

        self.stats = {"sentences": 0, "ok": 0, "fail": 0, "played": 0,
                      "audio_sec": 0.0, "synth_sec": 0.0, "watchdog": 0}

        # 前置检查：缺东西就直接降级，不要等到第一次说话才炸
        if self.cfg.enabled:
            if not Path(self.cfg.python).is_file():
                self._disable(f"找不到 TTS 的 python: {self.cfg.python}")
            elif not Path(self.cfg.worker_script).is_file():
                self._disable(f"找不到 worker 脚本: {self.cfg.worker_script}")

    # ========================================================
    # 状态
    # ========================================================

    @property
    def available(self) -> bool:
        return self.cfg.enabled and not self._disabled

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def recently_speaking(self) -> bool:
        """播报中，或刚结束不足 ignore_tail_sec 秒。

        带看门狗：万一合成卡死（机器满载时真的会），最多占用
        max_speak_sec 秒的"忽略语音"，之后强制恢复收音并杀掉 worker，
        不让助手一直聋着。
        """
        if self._speaking:
            if (self._speaking_since > 0
                    and time.time() - self._speaking_since > self.cfg.max_speak_sec):
                print(f"{_ts()} [TTS]   播报超时未完成（>"
                      f"{self.cfg.max_speak_sec:.0f}s），强制恢复收音")
                self._force_reset()
                return False
            return True
        if self._last_end_ts <= 0:
            return False
        return (time.time() - self._last_end_ts) < self.cfg.ignore_tail_sec

    def _force_reset(self) -> None:
        """看门狗动作：清空队列、解除播报标志，并异步杀掉卡住的 worker。

        注意：不能在这里直接拿 self._lock —— 正在跑的合成会把锁握到超时，
        那样"恢复收音"又要多等几十秒。把杀进程丢给后台线程做。
        """
        try:
            self._q.queue.clear()
        except Exception:
            pass
        self._speaking = False
        self._speaking_since = 0.0
        self._last_end_ts = time.time()
        self.stats["watchdog"] += 1
        threading.Thread(target=self._kill_worker_async,
                         name="TTS-Kill", daemon=True).start()

    def _kill_worker_async(self) -> None:
        with self._lock:
            self._kill_worker()

    def _disable(self, reason: str) -> None:
        if not self._disabled:
            print(f"{_ts()} [TTS]   不可用，本次跳过播报（{reason}）")
        self._disabled = True

    # ========================================================
    # 对外：预热（启动时后台加载模型，别让你的第一句话等 60 秒）
    # ========================================================

    def warmup(self) -> bool:
        if not self.available:
            return False
        with self._lock:
            proc = self._ensure_worker()
            return proc is not None

    # ========================================================
    # 对外：说一段话（非阻塞）
    # ========================================================

    def prewarm_synth(self, text: str = "嗯") -> bool:
        """空跑一次合成（不播放），把首句的冷启时间提前到后台。"""
        if not self.available:
            return False
        self._prewarm_left = 1
        self._q.put((text, None))
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name="TTS-Worker", daemon=True)
            self._thread.start()
        return True

    def speak(self, text: str, voice: Optional[str] = None) -> int:
        """把整段文本按句排进队列，立即返回（句数）。

        voice 非空时逐句覆盖默认音色（C2d：按说话人绑定音色播报）；
        空 / None 时仍用 self.cfg.voice，行为与改前一致。
        """
        if not self.available:
            return 0
        sentences = _cap_sentence_len(split_sentences(text))
        if not sentences:
            return 0
        v = (voice or "").strip() or None
        for s in sentences:
            self._q.put((s, v))
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name="TTS-Worker", daemon=True)
            self._thread.start()
        return len(sentences)

    def synthesize_once(self, text: str, play: bool = False) -> dict:
        """只合成一句，同步返回结果（可选播放）。

        与 speak() 的区别：
            - 不排队、不起播报线程、不改 is_speaking（不动正式播报链路）；
            - 走同一把 self._lock，所以和正在播报的句子会自动排队，不会串包。

        返回：{ok, path, dur, elapsed, played, voice} 或 {ok: False, error}
        """
        if not self.available:
            return {"ok": False, "error": "TTS 不可用（已停用或配置缺项）"}
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "文本为空"}

        wav, elapsed = self._synthesize(text)
        if wav is None:
            return {"ok": False,
                    "error": "合成失败（详见 data/tts_data/tts_worker.err）",
                    "elapsed": round(elapsed, 2)}

        dur = None
        try:
            import soundfile as sf
            info = sf.info(str(wav))
            if info.samplerate:
                dur = round(info.frames / info.samplerate, 2)
        except Exception:
            pass

        played = False
        if play:
            played = self._play(wav)

        return {"ok": True, "path": str(wav), "dur": dur,
                "elapsed": round(elapsed, 2), "played": played,
                "voice": self.cfg.voice}

    # ========================================================
    # 内部：消费队列
    # ========================================================

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            # 队列元素是 (句子, 逐句音色)；兼容旧的纯字符串元素
            if isinstance(item, (tuple, list)):
                sentence = item[0] if item else ""
                voice = item[1] if len(item) > 1 else None
            else:
                sentence, voice = item, None
            try:
                self._speak_one(sentence, voice=voice)
            except Exception as e:
                self.stats["fail"] += 1
                print(f"{_ts()} [TTS]   播报异常: {type(e).__name__}: {e}")
            finally:
                self._q.task_done()
                if self._q.empty():
                    self._speaking = False
                    self._speaking_since = 0.0
                    self._last_end_ts = time.time()

    def _speak_one(self, sentence: str, voice: Optional[str] = None) -> None:
        if not self._speaking:
            self._speaking_since = time.time()
        self._speaking = True
        self.stats["sentences"] += 1

        wav, synth_sec = self._synthesize(sentence, voice=voice)
        if not wav:
            self.stats["fail"] += 1
            return

        self.stats["ok"] += 1
        self.stats["synth_sec"] += synth_sec
        if self._prewarm_left > 0:
            self._prewarm_left -= 1
            print(f"{_ts()} [TTS]   预热合成完成（{synth_sec:.1f}s，不播放）")
            return
        print(f"{_ts()} [TTS]   合成完成（{synth_sec:.1f}s）: {sentence[:24]}")

        if self.cfg.play:
            if self._play(wav):
                self.stats["played"] += 1

    def _synthesize(self, sentence: str,
                    voice: Optional[str] = None) -> tuple[Optional[Path], float]:
        """发一句给 worker，等它合成，返回 (wav 路径, 耗时)。

        voice 非空时用这一句的覆盖音色；空 / None 回退 self.cfg.voice。
        """
        with self._lock:
            proc = self._ensure_worker()
            if proc is None:
                return None, 0.0

            self._req_id += 1
            req_id = self._req_id
            out = self._out_dir / f"tts_{int(time.time() * 1000)}_{req_id}.wav"
            req = {"id": req_id, "text": sentence, "out": str(out),
                   "voice": (voice or "").strip() or self.cfg.voice}

            t0 = time.time()
            try:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except Exception as e:
                self._kill_worker()
                print(f"{_ts()} [TTS]   写入失败: {type(e).__name__}: {e}")
                return None, 0.0

            reply = self._read_reply(proc, req_id, self.cfg.sentence_timeout_sec)
            elapsed = time.time() - t0
            if reply is None:
                self._kill_worker()
                print(f"{_ts()} [TTS]   合成超时（{elapsed:.1f}s），已重启 worker")
                return None, elapsed
            if not reply.get("ok"):
                print(f"{_ts()} [TTS]   合成失败: {reply.get('error')}")
                return None, elapsed

            wav = Path(reply.get("audio_path") or out)
            if not wav.is_file():
                print(f"{_ts()} [TTS]   wav 不存在: {wav}")
                return None, elapsed

            self.stats["audio_sec"] += float(reply.get("dur") or 0.0)
            self._trim_files()
            return wav, elapsed

    def _read_reply(self, proc: subprocess.Popen, req_id: int,
                    timeout: float) -> Optional[dict]:
        """从读队列里等对应 id 的应答（带真正的超时）"""
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            line = self._pop_line(remaining)
            if line is None:
                if proc.poll() is not None:
                    return None
                continue
            try:
                obj = json.loads(line[len(MARK):])
            except Exception:
                continue
            if int(obj.get("id", -1)) == req_id:
                return obj

    # ---------------- 读线程 ----------------

    def _start_reader(self, proc: subprocess.Popen) -> None:
        def _loop():
            try:
                for raw in proc.stdout:
                    self._rx.put(raw.rstrip("\n"))
            except Exception:
                pass
            finally:
                self._rx.put(None)      # 结束标记

        self._reader = threading.Thread(target=_loop, name="TTS-Reader", daemon=True)
        self._reader.start()

    def _pop_line(self, timeout: float) -> Optional[str]:
        """取一行协议输出；超时返回 None，读到 EOF 也返回 None。"""
        try:
            line = self._rx.get(timeout=max(0.01, timeout))
        except queue.Empty:
            return None
        if line is None:
            return None
        return line

    # ========================================================
    # worker 生命周期
    # ========================================================

    def _ensure_worker(self) -> Optional[subprocess.Popen]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if self._disabled:
            return None
        if self._restarts >= 2:
            self._disable("worker 连续失败 2 次")
            return None

        self._out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [self.cfg.python, self.cfg.worker_script,
               "--tts-root", self.cfg.tts_root, "--voice", self.cfg.voice]
        # worker 的 stderr 留着：加载失败/超时时只能靠它定位
        err_path = self._out_dir.parent / "tts_worker.err"
        try:
            err_fh = open(err_path, "a", encoding="utf-8", errors="replace")
            err_fh.write(f"\n===== {_ts()} 启动 worker =====\n")
            err_fh.flush()
        except Exception:
            err_fh = None
        try:
            # 子进程 stdio 必须是 UTF-8：若调用方环境没设 PYTHONIOENCODING，cp936 系统下
            # env-ai 子进程的 stdin/stdout 会退回 GBK，中文 JSON 请求乱码后 MOSS 会报
            # pybind cast 错（Unable to cast ... '?'）。只传给 worker，不改全局 os.environ。
            proc = subprocess.Popen(
                cmd,
                cwd=self.cfg.tts_root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=(err_fh if err_fh else subprocess.DEVNULL),
                text=True,
                encoding="utf-8",
                bufsize=1,
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     "PYTHONUTF8": "1"},
            )
        except Exception as e:
            self._restarts += 1
            print(f"{_ts()} [TTS]   启动 worker 失败: {type(e).__name__}: {e}")
            return None

        # 2026-12-04 实测：MOSS 冷启（第一次跑、磁盘缓存是冷的）要 94.8 秒，
        # 热缓存 5.7 秒；GPT-SoVITS 加载 62.9 秒、首个推理还要几十秒；
        # rustlarynx 没有模型可加载（0.02 秒就绪）。原来只等 150 秒，
        # GSV 正好卡在窗口外被强杀 —— 表现就是"整轮没声音"。
        print(f"{_ts()} [TTS]   正在启动语音引擎"
              f"（冷启 MOSS≈95s、GSV≈63s、rustlarynx 实测 0.02s；最多等 "
              f"{self.cfg.load_timeout_sec:.0f} 秒）...")
        self._start_reader(proc)
        deadline = time.time() + self.cfg.load_timeout_sec
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            line = self._pop_line(remaining)
            if line is None:
                if proc.poll() is not None:
                    break
                continue
            if not line.startswith(MARK):
                continue
            try:
                obj = json.loads(line[len(MARK):])
            except Exception:
                continue
            if obj.get("event") == "ready":
                print(f"{_ts()} [TTS]   语音模型就绪"
                      f"（{obj.get('load_sec')}s, voice={obj.get('voice')}）")
                self._proc = proc
                self._restarts = 0
                return proc
            if obj.get("ok") is False:
                print(f"{_ts()} [TTS]   worker 初始化失败: {obj.get('error')}")
                break

        self._restarts += 1
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            pass
        print(f"{_ts()} [TTS]   worker 未能就绪，本次跳过"
              f"（详情见 data/tts_data/tts_worker.err）")
        return None

    def _kill_worker(self) -> None:
        proc = self._proc
        self._proc = None
        # 清空读队列，避免上一个 worker 的残留行被当成本次的应答
        while True:
            try:
                self._rx.get_nowait()
            except queue.Empty:
                break
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self._restarts += 1

    # ========================================================
    # 播放与清理
    # ========================================================

    # 这些名字是"虚拟声卡"：Steam 串流、NVIDIA 虚拟输出、VB-Cable 等，
    # 声音进去就没了，必须跳过（实测 Windows 默认设备就是 Steam Streaming Speakers）
    _VIRTUAL_HINTS = ("steam", "virtual", "nvidia", "vb-audio", "voicemeeter",
                      "obs", "sound mapper", "主声音驱动程序", "microsoft sound mapper")

    def _resolve_device(self, sd):
        """决定往哪个声卡播：先看配置，再自动挑第一个"真实"输出设备。"""
        want = (getattr(self.cfg, "output_device", "") or "").strip()
        devs = sd.query_devices()
        if want:
            try:
                return int(want)
            except ValueError:
                pass
            low = want.lower()
            for i, d in enumerate(devs):
                if d["max_output_channels"] > 0 and low in d["name"].lower():
                    print(f"{_ts()} [TTS]   使用指定声卡 [{i}] {d['name']}")
                    return i
            print(f"{_ts()} [TTS]   没找到声卡「{want}」，改为自动挑选")

        try:
            default = sd.default.device[1]
        except Exception:
            default = -1

        def _real(i: int, name: str) -> bool:
            low = name.lower()
            return not any(h in low for h in self._VIRTUAL_HINTS)

        # 默认设备如果是真实的就直接用
        if 0 <= default < len(devs) and devs[default]["max_output_channels"] > 0 \
                and _real(default, devs[default]["name"]):
            return default
        # 否则挑第一个真实的（优先 2 声道、44.1/48kHz 的板载声卡）
        for i, d in enumerate(devs):
            if d["max_output_channels"] >= 2 and _real(i, d["name"]):
                print(f"{_ts()} [TTS]   默认声卡是虚拟设备，改播到 [{i}] {d['name']}")
                return i
        return None

    def _play(self, wav: Path) -> bool:
        try:
            import sounddevice as sd
            import soundfile as sf
            data, sr = sf.read(str(wav), dtype="float32", always_2d=False)
            dev = self._resolve_device(sd)
            sd.play(data, sr, device=dev)   # 按 wav 自带采样率播，不重采样
            sd.wait()
            if self.stats.get("played", 0) == 0:
                name = sd.query_devices(dev)["name"] if dev is not None else "(系统默认)"
                print(f"{_ts()} [TTS]   发声设备: {name}")
            return True
        except Exception as e:
            print(f"{_ts()} [TTS]   播放失败（不影响主流程）: {type(e).__name__}: {e}")
            return False

    def _trim_files(self) -> None:
        try:
            files = sorted(self._out_dir.glob("*.wav"),
                           key=lambda p: p.stat().st_mtime)
            for p in files[: max(0, len(files) - self.cfg.keep_files)]:
                try:
                    p.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with self._lock:
            self._kill_worker()

    def stats_dict(self) -> dict:
        d = dict(self.stats)
        d["voice"] = self.cfg.voice
        d["available"] = self.available
        d["restarts"] = self._restarts
        return d
