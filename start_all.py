#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
start_all.py —— 家庭助手一键启动器

特性：
    - 一键启动所有服务（CV / ASR / Controller / [LLM] / [TTS]）
    - 蜂群（hive）默认随启动器一起起；缺 hive_data/identity.json 时自动跳过并提示
    - 陌生人播报默认按 config/phone.json 的 stranger.mode（默认 off），可用 --stranger-mode 覆盖
    - 每个服务用独立 Python 解释器（不同环境隔离）
    - 选择性启用：--only / --disable
    - Controller 自动感知启用的服务（不订阅未启动的服务）
    - Controller 启动前等上游端口就绪（解决 CV 冷启动 15s 问题）
    - 区分"用户主动停止"和"异常退出"（不再误报 [ERR]）
    - **支持视觉 LLM 模式**（--vision-llm）
    - 统一日志输出（带服务名前缀 + 时间戳）
    - Ctrl+C 优雅停止

用法：
    cd /d "E:\\...\\Assistant"

    # 全启（默认，Controller 用纯文本 LLM）
    python start_all.py

    # 视觉 LLM 模式（Controller 通知 CV 禁用 YOLO/annotator/affect）
    # 注意：LLM 服务需要你手动用 launcher.py 启动视觉模型
    python start_all.py --vision-llm

    # 只启 ASR + Controller（省显存）
    python start_all.py --only asr ctrl

    # 启用 LLM（start_all.py 自带的纯文本 MiniCPM5-2B）
    python start_all.py --enable llm

    # 查看所有服务
    python start_all.py --list
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ============================================================
# 路径配置
# ============================================================

ROOT = Path(__file__).resolve().parent

SNN_PYTHON = Path(
    r"<PYTHON_EXE>"
)
SYSTEM_PYTHON = Path(
    r"<SYSTEM_PYTHON>\python.exe"
)
TTS_PYTHON = Path(
    r"D:\BaiduNetdiskDownload\GPT-SoVITS-20250606v2pro\runtime\python.exe"
)
TTS_DIR = Path(r"D:\BaiduNetdiskDownload\GPT-SoVITS-20250606v2pro")
LLAMACPP_DIR = Path(r"<LLAMACPP>")


def _pick_llama_bin(root=None):
    """llama.cpp 的版本目录：优先 llamacpp 里 launcher.py 固定的那个，否则用最新 build。

    这样以后升级 llama.cpp 只要改 launcher.py 那边，这里不用动。
    """
    root = Path(root or LLAMACPP_DIR)
    try:
        cands = []
        for p in root.iterdir():
            if not p.is_dir() or not (p / "llama-server.exe").is_file():
                continue
            m = re.match(r"llama-b(\d+)-", p.name, re.IGNORECASE)
            if m:
                cands.append((int(m.group(1)), p))
        if not cands:
            return root
        pin = root / ".launcher_llama.json"
        if pin.is_file():
            try:
                active = json.loads(pin.read_text(encoding="utf-8")).get("active")
            except Exception:
                active = None
            for _b, p in cands:
                if p.name == active:
                    return p
        return sorted(cands, key=lambda x: x[0], reverse=True)[0][1]
    except OSError:
        return root


LLAMA_BIN = _pick_llama_bin(LLAMACPP_DIR)

LOG_DIR = ROOT / "data" / "logs"

# 蜂群（HiveLink）默认端口与身份文件（与 启动蜂群.bat / hive/run_hive.py 默认值一致）
HIVE_MAIN_PORT = 8940
HIVE_ADMIN_PORT = 8941
HIVE_DISCOVERY_PORT = 8931
HIVE_IDENTITY_PATH = ROOT / "hive_data" / "identity.json"


# ============================================================
# 启动设置（launcher WebUI 写在这里，缺省回退默认值）
# ============================================================

LAUNCHER_JSON = ROOT / "config" / "launcher.json"


def load_launcher_cfg() -> dict:
    """读 config/launcher.json；没有就返回空 dict（保持旧行为）。"""
    try:
        import json

        return json.loads(LAUNCHER_JSON.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


# ============================================================
# 服务定义
# ============================================================

@dataclass
class Service:
    key: str
    name: str
    cwd: Path
    python: Path
    use_python: bool = True
    args: list[str] = field(default_factory=list)
    env: dict = field(default_factory=dict)
    enabled: bool = True
    startup_delay: float = 0.0
    log_file: Optional[str] = None
    # 健康检查端口（用于 Controller 启动前等待上游就绪）
    # None 表示不等待（如 LLM / TTS 的依赖关系不严格）
    ready_port: Optional[int] = None

    def full_cmd(self) -> list[str]:
        cmd = [str(self.python)] if self.use_python else []
        cmd.extend(self.args)
        return cmd


# 基础服务清单（不含 Controller——它需要动态生成 args）
BASE_SERVICES: list[Service] = [
    Service(
        key="cv", name="CV  ",
        cwd=ROOT / "CV",
        python=SNN_PYTHON,
        args=["run_cv_service.py"],
        ready_port=8100,
    ),
    Service(
        key="asr", name="ASR ",
        cwd=ROOT / "ASR",
        python=SNN_PYTHON,
        args=["run_stream_service.py"],
        ready_port=8201,
    ),
    Service(
        key="hive", name="HIVE ",
        cwd=ROOT,
        python=SNN_PYTHON,
        args=["hive/run_hive.py", "--data-dir", "hive_data"],
        log_file="hive.log",
        ready_port=HIVE_MAIN_PORT,
    ),
    Service(
        key="llm", name="LLM ",
        cwd=LLAMA_BIN,
        python=SYSTEM_PYTHON,
        use_python=False,
        args=[
            "llama-server.exe",
            "-m", str(LLAMACPP_DIR / "minicpm5-1b-f16.gguf"),
            "-ngl", "99",
            "-np", "1",
            "--host", "127.0.0.1",
            "--port", "8080",
            "-c", "4096",
            "-fa", "on",
            # 关闭"思考"：1B 是全思考模型，思考会先吃 token，短上限时正文为空。
            # 注意：b11598 的 `--reasoning-budget 0` 实测无效（仍返回思考、正文为空），
            # 必须用 `-rea 0` 才真的关掉。
            "-rea", "0",
        ],
        enabled=False,
        ready_port=8080,
    ),
    # 注意：TTS 不是一个独立进程。Controller 会用 env-ai 的 python
    # 自己 spawn `TTS/tts_worker.py`（MOSS-TTS）；这里只需要决定
    # 是否给 Controller 传 --no-tts（见 compute_ctrl_args 的 tts_wanted）。
]


# Controller 启动前的最小延迟（在等端口就绪之前）
CTRL_STARTUP_DELAY = 3.0

# 等待上游端口就绪的最长时间（秒）
UPSTREAM_READY_TIMEOUT = 75.0

# 关键服务：挂了会显著影响整体能力，退出时用 [WARN] 醒目提示
CRITICAL_KEYS = {"cv", "asr", "ctrl"}


# ============================================================
# 日志
# ============================================================

def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    return f"{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}"


def _print(msg: str = ""):
    print(msg, flush=True)


def _mask_secret_args(args: list[str]) -> list[str]:
    """把命令行里的密钥值打码（只用于打印；返回新列表，不改原列表）。"""
    out: list[str] = []
    hide_next = False
    for arg in args:
        if hide_next:
            if not arg:
                out.append(arg)
            elif len(arg) >= 20:
                out.append(f"{arg[:3]}***{arg[-3:]}")
            else:
                out.append("***")
            hide_next = False
            continue
        low = arg.lower()
        if low == "--llm-api-key":
            out.append(arg)
            hide_next = True
            continue
        if low.startswith("--llm-api-key="):
            prefix = arg[:len("--llm-api-key=")]
            value = arg[len("--llm-api-key="):]
            if not value:
                out.append(arg)
            elif len(value) >= 20:
                out.append(f"{prefix}{value[:3]}***{value[-3:]}")
            else:
                out.append(f"{prefix}***")
            continue
        out.append(arg)
    return out


# ============================================================
# 服务进程
# ============================================================

class ServiceProcess:

    def __init__(self, service: Service, quiet: bool = False):
        self.service = service
        self.quiet = quiet
        self.proc: Optional[subprocess.Popen] = None
        self._log_thread: Optional[threading.Thread] = None
        self._log_fp = None
        self._stop = threading.Event()
        # B2: 区分"用户主动停止"和"异常退出"
        self._terminated_by_us: bool = False

    def start(self) -> bool:
        svc = self.service

        if not svc.cwd.exists():
            _print(f"[Launcher] {svc.name} 工作目录不存在: {svc.cwd}")
            return False

        if svc.use_python:
            if not svc.python.exists():
                _print(f"[Launcher] {svc.name} Python 解释器不存在: {svc.python}")
                return False
        else:
            if not svc.args:
                _print(f"[Launcher] {svc.name} 未配置可执行文件")
                return False
            executable = Path(svc.args[0])
            if not executable.is_absolute():
                executable = svc.cwd / executable
            if not executable.exists():
                _print(f"[Launcher] {svc.name} 可执行文件不存在: {executable}")
                return False

        if svc.use_python and svc.args:
            first = svc.args[0]
            if first.endswith(".py") and not (svc.cwd / first).exists():
                _print(f"[Launcher] {svc.name} 脚本不存在: {svc.cwd / first}")
                return False

        env = os.environ.copy()
        env.update(svc.env)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_name = svc.log_file or f"{svc.key}.log"
        log_path = LOG_DIR / log_name
        try:
            self._log_fp = open(log_path, "w", encoding="utf-8")
        except Exception as e:
            _print(f"[Launcher] {svc.name} 无法创建日志文件: {e}")
            return False

        cmd = svc.full_cmd()
        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

            self.proc = subprocess.Popen(
                cmd,
                cwd=str(svc.cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except Exception as e:
            _print(f"[Launcher] {svc.name} 启动失败: "
                   f"{type(e).__name__}: {e}")
            if self._log_fp:
                self._log_fp.close()
                self._log_fp = None
            return False

        _print(f"[Launcher] {svc.name} 已启动 (pid={self.proc.pid})  "
               f"→ {log_path.name}")

        self._log_thread = threading.Thread(
            target=self._log_loop, daemon=True, name=f"log-{svc.key}",
        )
        self._log_thread.start()
        return True

    def _log_loop(self):
        proc = self.proc
        if proc is None or proc.stdout is None:
            return

        prefix = f"[{self.service.name}]"
        try:
            for line in proc.stdout:
                if self._stop.is_set():
                    break
                line = line.rstrip("\r\n")
                if not line:
                    continue

                if self._log_fp:
                    try:
                        self._log_fp.write(f"[{_ts()}] {line}\n")
                        self._log_fp.flush()
                    except Exception:
                        pass

                if not self.quiet:
                    _print(f"[{_ts()}] {prefix} {line}")
        except Exception as e:
            if not self._stop.is_set():
                _print(f"[Launcher] {self.service.name} 日志线程异常: {e}")

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def exit_code(self) -> Optional[int]:
        """进程退出码：None 表示仍在运行（或从未启动）"""
        if self.proc is None:
            return None
        return self.proc.poll()

    @property
    def terminated_by_us(self) -> bool:
        """是否由用户主动停止（Ctrl+C 或 stop_all）"""
        return self._terminated_by_us

    def stop(self, timeout: float = 5.0):
        self._terminated_by_us = True

        self._stop.set()
        proc = self.proc
        if proc is None or proc.poll() is not None:
            self._close_log()
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _print(f"[Launcher] {self.service.name} 未响应 terminate，强制 kill")
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        self._close_log()

    def _close_log(self):
        if self._log_fp:
            try:
                self._log_fp.close()
            except Exception:
                pass
            self._log_fp = None


# ============================================================
# 启动器
# ============================================================

class Launcher:

    def __init__(self, services: list[Service],
                 ctrl_args: Optional[list[str]] = None,
                 quiet: bool = False,
                 enable_ctrl: bool = True):
        self.services = services
        self.ctrl_args = ctrl_args or []
        self.quiet = quiet
        self.enable_ctrl = enable_ctrl
        self.processes: dict[str, ServiceProcess] = {}
        self._stop = threading.Event()
        # 退出汇总：key → (exit_code, terminated_by_us)
        self.exit_codes: dict[str, tuple[Optional[int], bool]] = {}

    def _build_ctrl_service(self) -> Service:
        """动态构造 Controller 服务，带上根据启用服务推导的参数"""
        args = ["run_controller.py"] + self.ctrl_args
        # WebUI 端口也要登记成"就绪端口"：否则启动前不会清掉上一次还没退的控制器，
        # 新进程 bind 8095 直接 10048 变成僵尸，用户连到的其实是旧进程（上下文/配置全是旧的）。
        port = None
        if "--no-webui" not in args:
            port = 8095
            try:
                port = int(args[args.index("--webui-port") + 1])
            except Exception:
                pass
        return Service(
            key="ctrl", name="CTRL",
            cwd=ROOT / "Controller",
            python=SNN_PYTHON,
            args=args,
            startup_delay=CTRL_STARTUP_DELAY,
            ready_port=port,
        )

    def _all_services(self) -> list[Service]:
        svcs = list(self.services)
        if self.enable_ctrl:
            svcs.append(self._build_ctrl_service())
        return svcs

    # --------------------------------------------------------
    # B1: 等待上游端口就绪
    # --------------------------------------------------------

    def _wait_upstream_ready(self, timeout: float = UPSTREAM_READY_TIMEOUT):
        targets = [
            (sp.service.key, sp.service.ready_port)
            for sp in self.processes.values()
            if sp.service.ready_port is not None
        ]
        if not targets:
            return

        _print(f"[Launcher] 等待上游服务就绪 (每个最多 {timeout:.0f}s)...")

        for key, port in targets:
            if self._stop.is_set():
                return
            # 已经能连上就直接过 —— 别等。
            # 2026-12-04 修：原来几个服务共用同一个 30 秒总期限，CV 首次启动
            # 要加载人脸模型 + YOLO + py-feat（实测 40–80 秒），把额度吃光后
            # 后面的 ASR 明明早就绪了，也被打印成「等待超时，可能未就绪」。
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                    _print(f"[Launcher] {key} (:{port}) 已就绪")
                    continue
            except OSError:
                pass
            holder = self.processes.get(key)
            ok = self._wait_port(key, "127.0.0.1", port, timeout,
                                 proc=getattr(holder, "proc", None))
            if ok == "died":
                _print(f"[Launcher] [WARN] {key} 启动失败：进程已退出"
                       f"（端口 {port} 可能被别的实例占着）")
            elif ok:
                _print(f"[Launcher] {key} (:{port}) 已就绪")
            else:
                _print(f"[Launcher] [WARN] {key} (:{port}) 等了 {timeout:.0f}s 还没开，"
                       f"Controller 将自行重连")

    def _wait_port(self, key: str, host: str, port: int,
                   timeout: float, proc=None):
        deadline = time.time() + timeout
        first_try = True
        while time.time() < deadline:
            if self._stop.is_set():
                return False
            # 自己起的进程已经死了就别再等——端口能连上也是别人的
            if proc is not None and proc.poll() is not None:
                return "died"
            try:
                with socket.create_connection((host, port), timeout=0.5):
                    return True
            except OSError:
                if first_try:
                    _print(f"[Launcher] 等待 {key} (:{port}) 启动...")
                    first_try = False
                time.sleep(0.3)
        return False

    # --------------------------------------------------------
    # 端口占用：认出"是不是我们自己的旧进程"
    # --------------------------------------------------------
    _OUR_SCRIPTS = (
        "run_stream_service.py", "run_controller.py", "run_cv_service.py",
        "llama-server.exe", "tts_worker.py", "run_launcher.py",
        "assistant_bridge.py", "run_gateway.py",
    )

    @staticmethod
    def _port_owner(port: int):
        """返回占着这个端口的 (pid, 进程名, 命令行)；没人占返回 None。"""
        try:
            import psutil
        except Exception:
            return None
        try:
            for c in psutil.net_connections(kind="inet"):
                if (c.status == psutil.CONN_LISTEN
                        and c.laddr and c.laddr.port == port and c.pid):
                    try:
                        pr = psutil.Process(c.pid)
                        return (c.pid, pr.name(), " ".join(pr.cmdline()))
                    except Exception:
                        return (c.pid, "?", "")
        except Exception:
            return None
        return None

    @staticmethod
    def _hive_owner():
        """8940/8941 任一被占用时返回 (port, (pid, name, cmdline))；空闲返回 None。"""
        for port in (HIVE_MAIN_PORT, HIVE_ADMIN_PORT):
            owner = Launcher._port_owner(port)
            if owner is not None:
                return port, owner
        return None

    @staticmethod
    def _is_hive_cmdline(name: str, cmdline: str) -> bool:
        return "run_hive.py" in f"{name or ''} {cmdline or ''}".lower()

    def _hive_precheck(self) -> str:
        """蜂群启动前检查：'' 可启动；'uninit' 未初始化；'running' 已在跑；'foreign' 端口被占。"""
        owner = self._hive_owner()
        if owner is not None:
            port, (pid, name, cmdline) = owner
            if self._is_hive_cmdline(name, cmdline):
                _print(f"[Launcher] 蜂群已在运行（pid={pid}，端口 {port}），跳过启动")
                return "running"
            _print(f"[Launcher] [WARN] 蜂群端口 {port} 被别的程序占着（{name} pid={pid}），跳过蜂群")
            return "foreign"
        if not HIVE_IDENTITY_PATH.is_file():
            _print("[Launcher] 蜂群: 跳过（还没初始化：找不到 hive_data\\identity.json）")
            _print("[Launcher]   想和启动器一起起蜂群：先双击『启动蜂群.bat』完成首次初始化/配对。")
            return "uninit"
        return ""

    def _free_port_if_ours(self, key: str, port: int) -> bool:
        """端口被占时处理一次。

        返回 True = 端口现在可用（本来就空闲，或清掉了自己的旧进程）；
        返回 False = 被别的程序占着，不该再起这个服务。
        """
        owner = self._port_owner(port)
        if owner is None:
            return True
        pid, name, cmdline = owner
        mine = any(s in (cmdline or "").lower() or s in (name or "").lower()
                   for s in self._OUR_SCRIPTS)
        if not mine:
            _print(f"[Launcher] [WARN] 端口 {port} 被别的程序占着"
                   f"（{name} pid={pid}），跳过 {key}")
            return False

        _print(f"[Launcher] 端口 {port} 上还挂着上次的 {key}"
               f"（pid={pid}），先清掉再启动")
        try:
            import psutil
            pr = psutil.Process(pid)
            for child in pr.children(recursive=True):
                try:
                    child.kill()
                except Exception:
                    pass
            pr.kill()
            pr.wait(timeout=8)
        except Exception as e:
            _print(f"[Launcher] 清理失败（{type(e).__name__}），仍尝试启动")
        # 等端口真正释放（最多 6 秒）
        deadline = time.time() + 6
        while time.time() < deadline:
            if self._port_owner(port) is None:
                _print(f"[Launcher] 端口 {port} 已释放")
                return True
            time.sleep(0.3)
        _print(f"[Launcher] [WARN] 端口 {port} 仍被占用，服务可能起不来")
        return True

    # --------------------------------------------------------
    # 主启动流程
    # --------------------------------------------------------

    def start_all(self):
        all_svcs = self._all_services()
        order = str(load_launcher_cfg().get("start_order") or "vision")

        _print("=" * 78)
        _print(" 家庭助手 · 一键启动器")
        _print("=" * 78)
        _print(f" 项目根目录: {ROOT}")
        _print(f" 日志目录:   {LOG_DIR}")
        _print(f" 服务数量:   {len(all_svcs)}")
        _print("-" * 78)
        for svc in all_svcs:
            enabled_str = "启用" if svc.enabled else "禁用"
            delay_str = f" (延迟 {svc.startup_delay}s)" if svc.startup_delay else ""
            _print(f"  [{svc.key:<5s}] {svc.name.strip():<6s} "
                   f"{enabled_str}{delay_str}")
            _print(f"           cwd: {svc.cwd}")
            _print(f"           py:  {svc.python}")
            if svc.ready_port is not None:
                _print(f"           就绪端口: :{svc.ready_port}")
            if svc.key == "hive":
                _print(f"           蜂群端口: 主 :{HIVE_MAIN_PORT} / 管理页 :{HIVE_ADMIN_PORT} / UDP 发现 :{HIVE_DISCOVERY_PORT}")
            if svc.key == "ctrl" and self.ctrl_args:
                _print(f"           args: {' '.join(_mask_secret_args(self.ctrl_args))}")
        _print("=" * 78)
        _print("")

        # ---- 逐个启动 ----
        hive_skipped: set[str] = set()
        for svc in all_svcs:
            if not svc.enabled:
                continue

            if self._stop.is_set():
                break

            # --- Controller：先等最小延迟，再等所有上游端口就绪 ---
            if svc.key == "ctrl":
                if svc.startup_delay > 0:
                    _print(f"[Launcher] 等待 {svc.startup_delay}s "
                           f"(Controller 最小延迟)...")
                    if self._stop.wait(timeout=svc.startup_delay):
                        break
                # B1: 等上游端口就绪（解决 CV 冷启动 15s 问题）
                self._wait_upstream_ready(timeout=UPSTREAM_READY_TIMEOUT)

            # --- 其他服务：只看固定延迟 ---
            elif svc.startup_delay > 0:
                _print(f"[Launcher] 等待 {svc.startup_delay}s 后启动 {svc.name}...")
                if self._stop.wait(timeout=svc.startup_delay):
                    break

            # --- 蜂群：不抢/不杀已有实例；缺身份先跳过 ---
            if svc.key == "hive":
                _hive_state = self._hive_precheck()
                if _hive_state:
                    hive_skipped.add(_hive_state)
                    continue

            sp = ServiceProcess(svc, quiet=self.quiet)
            # 端口上若还挂着上次的实例，先清掉（否则新进程 bind 失败，
            # 而"就绪探测"会被旧实例骗过去，显示假的"已就绪"）
            if svc.ready_port:
                if not self._free_port_if_ours(svc.key, svc.ready_port):
                    continue
            if sp.start():
                self.processes[svc.key] = sp
            else:
                _print(f"[Launcher] {svc.name} 启动失败，跳过")
                continue

            # ---- 启动顺序（2026-10-22）：视觉/语音优先时，等它端口就绪再起下一个 ----
            want_first = (("cv" if order == "vision" else "asr")
                          if order in ("vision", "voice") else None)
            if svc.key == want_first and svc.ready_port:
                label = "视觉优先" if order == "vision" else "语音优先"
                _print(f"[Launcher] {label}：等 {svc.key} 就绪再继续（最多 30s）...")
                if self._wait_port(svc.key, "127.0.0.1", svc.ready_port,
                                   timeout=30.0):
                    _print(f"[Launcher] {svc.key} 已就绪，继续启动其余服务")
                else:
                    _print(f"[Launcher] {svc.key} 30s 内未就绪，继续启动其余服务")

        if not self.processes:
            if "running" in hive_skipped:
                _print("[Launcher] 蜂群已在运行，本次没有需要新启动的服务")
            elif "uninit" in hive_skipped:
                _print("[Launcher] 蜂群还没初始化，已跳过；其它服务也没启用")
            else:
                _print("[Launcher] 没有任何服务成功启动")
            return

        _print("")
        _print("=" * 78)
        _print(f" 已启动 {len(self.processes)} 个服务")
        _print(" 按 Ctrl+C 停止所有服务")
        _print("=" * 78)
        _print("")

        try:
            self._monitor_loop()
        except KeyboardInterrupt:
            _print("\n[Launcher] 收到中断信号")
        finally:
            self.stop_all()
            self._print_summary()

    # --------------------------------------------------------
    # 监控循环
    # --------------------------------------------------------

    def _monitor_loop(self):
        while not self._stop.is_set():
            dead = [
                key for key, sp in self.processes.items()
                if not sp.is_alive()
            ]

            for key in dead:
                sp = self.processes.pop(key)
                rc = sp.exit_code
                was_terminated = sp.terminated_by_us
                self.exit_codes[key] = (rc, was_terminated)

                name = sp.service.name.strip()
                is_critical = key in CRITICAL_KEYS

                if is_critical and not was_terminated:
                    _print(
                        f"[Launcher] [WARN] 关键服务 {name} 已退出 "
                        f"(exit={rc}) —— 该服务功能已不可用"
                    )
                elif was_terminated:
                    _print(f"[Launcher] 服务 {name} 已停止")
                else:
                    _print(
                        f"[Launcher] 服务 {name} 已退出 (exit={rc})"
                    )

            if self.processes:
                time.sleep(1)
                continue

            _print("[Launcher] 所有服务已退出，监控结束")
            break

    def stop_all(self):
        self._stop.set()
        if not self.processes:
            return

        _print("")
        _print("=" * 78)
        _print(" 停止所有服务...")
        _print("=" * 78)

        keys = list(self.processes.keys())
        for key in reversed(keys):
            sp = self.processes.get(key)
            if sp is None:
                continue
            _print(f"[Launcher] 停止 {sp.service.name.strip()}...")
            sp.stop(timeout=5.0)
            self.exit_codes[key] = (sp.exit_code, True)

        self.processes.clear()
        _print("[Launcher] 全部已停止")

    # --------------------------------------------------------
    # 退出汇总表
    # --------------------------------------------------------

    def _print_summary(self):
        if not self.exit_codes:
            return

        _print("")
        _print("=" * 78)
        _print(" 服务退出汇总")
        _print("=" * 78)
        _print(f"  {'KEY':<8s} {'NAME':<8s} {'EXIT':<8s} 状态")
        _print("  " + "-" * 70)

        for key, (rc, was_terminated) in self.exit_codes.items():
            name = key
            for svc in BASE_SERVICES:
                if svc.key == key:
                    name = svc.name.strip()
                    break
            if key == "ctrl":
                name = "CTRL"

            rc_str = str(rc) if rc is not None else "-"

            if was_terminated:
                status = "已停止（用户主动）"
                mark = "      "
            elif rc is None:
                status = "未知（可能未启动）"
                mark = "      "
            elif rc == 0:
                status = "正常退出"
                mark = "      "
            else:
                status = "异常退出"
                mark = "[ERR] "

            _print(f"  {key:<8s} {name:<8s} {rc_str:<8s} {mark}{status}")

        _print("=" * 78)


# ============================================================
# ASR 会话辅助
# ============================================================

def _start_asr_session(source: str, language: str,
                       wait_before: float = 6.0):
    def _run():
        time.sleep(wait_before)
        try:
            import requests
            r = requests.post(
                "http://127.0.0.1:8201/start",
                json={"source": source, "language": language},
                timeout=10,
            )
            if r.status_code == 200 and r.json().get("ok"):
                _print(f"[Launcher] ASR 会话已启动 "
                       f"(source={source}, lang={language})")
            else:
                _print(f"[Launcher] ASR 会话启动失败: {r.text[:150]}")
        except Exception as e:
            _print(f"[Launcher] ASR 会话启动异常: "
                   f"{type(e).__name__}: {e}")

    threading.Thread(target=_run, daemon=True, name="asr-session").start()


# ============================================================
# 服务清单解析
# ============================================================

ALL_KEYS = {"cv", "asr", "ctrl", "llm", "tts", "phone", "hive"}


def resolve_services(args) -> list[Service]:
    services = [
        Service(
            key=s.key, name=s.name, cwd=s.cwd, python=s.python,
            use_python=s.use_python,
            args=list(s.args), env=dict(s.env),
            enabled=s.enabled, startup_delay=s.startup_delay,
            log_file=s.log_file, ready_port=s.ready_port,
        )
        for s in BASE_SERVICES
    ]

    # ---- 先套启动器设置（--only / --disable / --enable 仍然优先）----
    cfg_launcher = load_launcher_cfg()
    lsvc = cfg_launcher.get("services") or {}
    if lsvc:
        for s in services:
            if s.key in lsvc:
                s.enabled = bool(lsvc[s.key])

    # ---- LLM 模型与参数也听启动器的 ----
    llm_cfg = cfg_launcher.get("llm") or {}
    backend = str(llm_cfg.get("backend") or "local").strip().lower()
    external_api = backend in ("openai", "api", "external")
    if external_api:
        # 外部 API：不启动本地 llama-server，显存全省下来
        for s in services:
            if s.key == "llm":
                s.enabled = False
    if llm_cfg:
        for s in services:
            if s.key != "llm":
                continue
            model = str(llm_cfg.get("model") or "").strip()
            model_path = str(llm_cfg.get("model_path") or "").strip()
            mmproj_path = str(llm_cfg.get("mmproj_path") or "").strip()
            # 优先用绝对路径（用户在启动器里指定的目录/模型）
            target = Path(model_path) if model_path and Path(model_path).is_file() \
                else (LLAMACPP_DIR / model if model else None)
            if target is not None:
                s.args = [
                    "llama-server.exe",
                    "-m", str(target),
                    "-ngl", str(int(llm_cfg.get("ngl") or 99)),
                    "-np", str(max(1, int(llm_cfg.get("parallel", 2) or 2))),
                    "--host", "127.0.0.1",
                    "--port", "8080",
                    "-c", str(int(llm_cfg.get("ctx") or 4096)),
                ]
                if llm_cfg.get("fa", True):
                    s.args += ["-fa", "on"]
                # 视觉模型：把投影器一起传（同目录的 mmproj-*.gguf）
                if mmproj_path and Path(mmproj_path).is_file():
                    s.args += ["--mmproj", str(Path(mmproj_path))]
                # 草稿模型：投机解码（dspark 类型，最多一次猜 3 个 token）
                draft_path = str(llm_cfg.get("draft_path") or "").strip()
                if draft_path and Path(draft_path).is_file():
                    s.args += ["-md", str(Path(draft_path)), "-ngld", "99",
                               "--spec-type", "draft-dspark", "--spec-draft-n-max", "3"]
                rb = int(llm_cfg.get("reasoning_budget", 0))
                # 同上：用 -rea 而不是 --reasoning-budget（后者实测无效）。
                # 语义与启动器一致：0 = 关思考；-1（或正数）= 开思考
                s.args += ["-rea", ("0" if rb == 0 else "on")]

    if args.only:
        only_set = set(args.only)
        for s in services:
            s.enabled = (s.key in only_set)

    if args.disable:
        dis_set = set(args.disable)
        for s in services:
            if s.key in dis_set:
                s.enabled = False

    if args.enable:
        en_set = set(args.enable)
        for s in services:
            if s.key in en_set:
                s.enabled = True

    return services


def controller_enabled(services: list[Service],
                       args) -> bool:
    if args.only:
        return "ctrl" in args.only
    if args.disable and "ctrl" in args.disable:
        return False
    return True


def _tts_engine_label(cfg_launcher: dict) -> str:
    """日志里显示当前播报引擎的中文名（MOSS / GPT-SoVITS / DeepSeek API）。"""
    eng = str(((cfg_launcher.get("tts") or {}).get("engine")) or "moss").strip().lower()
    return {"moss": "MOSS（CPU）", "gsv": "GPT-SoVITS", "api": "DeepSeek API（云端）"}.get(eng, eng)


def want_tts(args, cfg_launcher: dict) -> bool:
    """TTS 不单独起进程：Controller 自己 spawn 对应引擎的 worker。
    这里只决定「要不要传 --no-tts」。优先级：命令行 > launcher.json > 默认开。"""
    want = bool((cfg_launcher.get("services") or {}).get("tts", True))
    if args.only:
        want = "tts" in args.only
    if args.disable and "tts" in args.disable:
        want = False
    if args.enable and "tts" in args.enable:
        want = True
    return want


def load_phone_cfg(path: Optional[Path] = None) -> dict:
    """读 config/phone.json（手机网关）。读不到就当成「没装手机」——绝不影响其它服务。"""
    try:
        p = Path(path) if path is not None else (ROOT / "config" / "phone.json")
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[Launcher] 读 config/phone.json 失败（忽略手机网关）: "
              f"{type(e).__name__}: {e}")
        return {}


STRANGER_MODES = ("off", "notify", "speak")
STRANGER_MODE_LABELS = {
    "off": "关",
    "notify": "开（仅提醒，不发声）",
    "speak": "开（语音播报）",
}


def stranger_cfg_from_phone(cfg_phone: dict) -> dict:
    """从 phone.json 的 stranger 段整理出展示/透传用配置（默认 mode=off 不变）。"""
    raw = cfg_phone.get("stranger") if isinstance(cfg_phone, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    mode = str(raw.get("mode") or "off").strip().lower()
    if mode not in STRANGER_MODES:
        mode = "off"
    out = dict(raw)
    out["mode"] = mode
    out.setdefault("cooldown_sec", 60)
    out.setdefault("quiet_enabled", True)
    out.setdefault("quiet_start", "23:00")
    out.setdefault("quiet_end", "07:00")
    out.setdefault("stranger_voice", False)
    out.setdefault("place", "客厅")
    return out


def effective_stranger_mode(args, cfg_phone: dict) -> str:
    """陌生人播报当前生效模式：命令行 --stranger-mode 覆盖 > phone.json > off。"""
    override = str(getattr(args, "stranger_mode", "") or "").strip().lower()
    if override in STRANGER_MODES:
        return override
    return stranger_cfg_from_phone(cfg_phone)["mode"]


def stranger_mode_label(mode: str) -> str:
    return STRANGER_MODE_LABELS.get(str(mode or "off"), str(mode))


def want_phone(args, cfg_phone: dict) -> bool:
    """要不要起手机网关。优先级：命令行 > config/phone.json 的 enabled。

    - 没给 --only 时：按配置（默认关，模板里写 true）
    - 给了 --only 时：只有把 phone 列进去才起（跟其它服务同一套规矩）
    - --disable phone / --no-phone：关；--enable phone：开
    """
    if getattr(args, "no_phone", False):
        return False
    want = bool(cfg_phone.get("enabled", False))
    if args.only:
        want = "phone" in args.only
    if getattr(args, "disable", None) and "phone" in args.disable:
        want = False
    if getattr(args, "enable", None) and "phone" in args.enable:
        want = True
    return want


def phone_gateway_url(args, cfg_phone: dict, phone_wanted: bool) -> str:
    """Controller 该接到哪个网关地址。命令行给了就用命令行的。"""
    explicit = str(getattr(args, "phone_url", "") or "").strip().rstrip("/")
    if explicit:
        return explicit
    if not phone_wanted:
        return ""
    try:
        port = int(cfg_phone.get("port", 8099) or 8099)
    except Exception:
        port = 8099
    return f"http://127.0.0.1:{port}"


def compute_ctrl_args(services: list[Service],
                      ctrl_enabled: bool,
                      vision_llm: bool = False,
                      tts_wanted: bool = True,
                      tts_voice: str = "",
                      tts_engine: str = "",
                      llm_cfg_ctx: dict | None = None,
                      phone_url: str = "") -> list[str]:   # ★ 视觉/播报/音色/上下文/手机
    """
    根据启用的服务和用户参数推导 Controller 的命令行参数。

    规则：
        - CV 未启用 → --no-cv
        - ASR 未启用 → --no-asr
        - --vision-llm → 加 --vision-llm（通知 CV 进入视觉模式）
    """
    if not ctrl_enabled:
        return []
    llm_cfg_ctx = llm_cfg_ctx or {}

    enabled = {s.key for s in services if s.enabled}
    ctrl_args = []
    if "cv" not in enabled:
        ctrl_args.append("--no-cv")
    if "asr" not in enabled:
        ctrl_args.append("--no-asr")
    # 只开 LLM（打字聊天 / 单测 /api/solo/*）也要让它活着：Controller 在没有**任何**
    # 订阅器时会在 10 秒后自己退出（防僵尸进程），但启动器是它的管理者，本来就负责收尾，
    # 所以这种"没有任何输入源"的启动要显式加 --keep-alive，否则日志里就是
    # 「警告：没有任何订阅器启动 → Controller 将在 10 秒后退出 → [WARN] 关键服务 CTRL 已退出」。
    if "cv" not in enabled and "asr" not in enabled:
        ctrl_args.append("--keep-alive")
    # 外部 API 后端下本地 llm 服务是"故意没启动"，不能因此关掉 Controller 的 LLM
    _be0 = str(llm_cfg_ctx.get("backend") or "local").strip().lower()
    if "llm" not in enabled and _be0 not in ("openai", "api", "external"):
        ctrl_args.append("--no-llm")
    # TTS 不是独立服务：由 Controller 自己 spawn worker（默认 MOSS，可切 GPT-SoVITS）
    if not tts_wanted:
        ctrl_args.append("--no-tts")
    else:
        _eng = (tts_engine or "moss").strip().lower()
        if _eng and _eng != "moss":
            ctrl_args.extend(["--tts-engine", _eng])
        if tts_voice:
            # 启动器里选的音色必须传下去，否则永远是默认音色（曾因此"选女声读出男声"）
            ctrl_args.extend(["--tts-voice", tts_voice])
    # ★ 视觉 LLM
    # 发声设备（留空 = 自动跳过 Steam 虚拟声卡，用真实声卡）
    _tts_dev = str(llm_cfg_ctx.get("_tts_device", "") or "").strip()
    if _tts_dev:
        ctrl_args.extend(["--tts-device", _tts_dev])

    # 外部 API 后端：地址 / 密钥 / 模型名（密钥由 Controller 打码后再打印）
    _be = str(llm_cfg_ctx.get("backend") or "local").strip().lower()
    if _be in ("openai", "api", "external"):
        _base = str(llm_cfg_ctx.get("api_base") or "").strip()
        _key = str(llm_cfg_ctx.get("api_key") or "").strip()
        _model = str(llm_cfg_ctx.get("api_model") or "").strip()
        ctrl_args.append("--llm-external")
        if _base:
            ctrl_args.extend(["--llm-url", _base])
        if _key:
            ctrl_args.extend(["--llm-api-key", _key])
        if _model:
            ctrl_args.extend(["--llm-model", _model])
        print(f"[Launcher] LLM 后端: 外部 API {_base or '(未配置地址)'}"
              f"  模型 {_model or '(服务端默认)'}")

    # 多轮上下文（启动器可自定义保留轮数与存活时间）
    try:
        _turns = int(llm_cfg_ctx.get("context_turns", 10))
    except Exception:
        _turns = 10
    try:
        _ttl = float(llm_cfg_ctx.get("context_ttl_sec", 300))
    except Exception:
        _ttl = 300.0
    ctrl_args.extend(["--context-turns", str(max(0, _turns)),
                      "--context-ttl", str(max(0.0, _ttl))])

    if vision_llm:
        ctrl_args.append("--vision-llm")
    # ★ 手机节点：地址非空才传，否则 Controller 完全不知道手机的存在
    _phone = str(phone_url or "").strip()
    if _phone:
        ctrl_args.extend(["--phone-url", _phone])
    return ctrl_args


# ============================================================
# 命令行入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="家庭助手一键启动器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--only", nargs="+", default=None,
                   help="只启动指定 key 的服务（cv / asr / ctrl / llm / tts / phone / hive）")
    g.add_argument("--disable", nargs="+", default=None,
                   help="禁用指定 key 的服务（其余按默认）")

    parser.add_argument("--enable", nargs="+", default=None,
                        help="额外启用默认禁用的服务（如 llm tts）")
    parser.add_argument("--list", action="store_true",
                        help="列出所有服务，不启动")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印最终命令，不启动任何服务")
    parser.add_argument("--quiet", action="store_true",
                        help="不实时打印子进程输出（只写日志）")
    parser.add_argument("--asr-source", default=None,
                        choices=["mic", "system"],
                        help="启动后自动开启 ASR 会话（音源）")
    parser.add_argument("--asr-language", default="zh",
                        help="ASR 会话语言（默认 zh）")

    # ★ 视觉 LLM：让 Controller 进入视觉模式
    parser.add_argument("--vision-llm", action="store_true",
                        help="视觉 LLM 模式：Controller 会通知 CV 服务禁用 "
                             "YOLO/annotator/affect（保留人脸识别）；"
                             "LLM 服务需你自己用 launcher.py 启动视觉模型")

    # ★ 手机节点（目-MU 网关）
    parser.add_argument("--phone-url", default="",
                        help="手机网关地址（如 http://127.0.0.1:8099）。"
                             "不给时：起了网关就自动接到 config/phone.json 的 port")
    parser.add_argument("--no-phone", action="store_true",
                        help="这次不起手机网关（即使 config/phone.json 里 enabled=true）")
    parser.add_argument("--stranger-mode", choices=["off", "notify", "speak"],
                        default=None, metavar="{off,notify,speak}",
                        help="陌生人播报模式覆盖（off=关 / notify=只提醒 / speak=语音播报）；"
                             "不给时按 config/phone.json 的 stranger.mode（默认 off，不写回配置）")

    args = parser.parse_args()

    # 校验 key
    for attr in ("only", "disable", "enable"):
        vals = getattr(args, attr)
        if vals:
            unknown = set(vals) - ALL_KEYS
            if unknown:
                print(f"[Launcher] 未知服务 key ({attr}): {unknown}")
                print(f"           可用: {sorted(ALL_KEYS)}")
                sys.exit(1)

    # ---- --list ----
    if args.list:
        print()
        print("=" * 78)
        print(" 可用服务：")
        print("=" * 78)
        for svc in BASE_SERVICES:
            status = "启用" if svc.enabled else "禁用"
            port_str = f"  (就绪端口 :{svc.ready_port})" if svc.ready_port else ""
            print(f"  [{svc.key:<6s}] {svc.name.strip():<8s}  {status}{port_str}")
            print(f"           cwd:    {svc.cwd}")
            if svc.use_python:
                print(f"           python: {svc.python}")
            else:
                print(f"           exe:    {svc.args[0] if svc.args else ''}")
            print(f"           args:   {' '.join(_mask_secret_args(svc.args))}")
            if svc.key == "hive":
                print(f"           ports:  :{HIVE_MAIN_PORT} (mTLS 主端口) / :{HIVE_ADMIN_PORT} (管理页) / UDP :{HIVE_DISCOVERY_PORT} (发现)")
                _howner = Launcher._hive_owner()
                if _howner is not None:
                    _hp, (_hpid, _hname, _hcmd) = _howner
                    if Launcher._is_hive_cmdline(_hname, _hcmd):
                        print(f"           状态:   已在运行（pid={_hpid}，端口 {_hp}；启动时会跳过不重复起）")
                    else:
                        print(f"           状态:   [WARN] 端口 {_hp} 被别的程序占用（pid={_hpid}）")
                elif not HIVE_IDENTITY_PATH.is_file():
                    print("           状态:   未初始化（缺 hive_data\\identity.json，默认启动时会跳过）")
                else:
                    print("           状态:   已初始化，端口空闲")
            print()
        print(f"  [ctrl  ] Controller  动态（总是尝试启动）")
        print(f"           cwd:    {ROOT / 'Controller'}")
        print(f"           python: {SNN_PYTHON}")
        print()
        _want = want_tts(args, load_launcher_cfg())
        _eng_name = _tts_engine_label(load_launcher_cfg())
        print(f"  [tts   ] TTS 播报  {'开（Controller 自启 ' + _eng_name + ' worker）' if _want else '关（--no-tts）'}")
        print(f"           python: {SNN_PYTHON} → Controller → 各引擎自己的 python 起对应 worker")
        print()
        _cfg_phone_list = load_phone_cfg()
        _want_phone_list = want_phone(args, _cfg_phone_list)
        _s_cfg_list = stranger_cfg_from_phone(_cfg_phone_list)
        _s_mode_list = effective_stranger_mode(args, _cfg_phone_list)
        if _want_phone_list:
            _phone_line = (f"开（面板 :{_cfg_phone_list.get('port', 8099)}，"
                           f"推送 :{_cfg_phone_list.get('push_port', 8930)}）")
        else:
            _phone_line = "关（config/phone.json 的 enabled，或 --no-phone）"
        print(f"  [phone ] 手机网关  {_phone_line}")
        _s_src = "命令行 --stranger-mode" if getattr(args, "stranger_mode", None) else "config/phone.json"
        if _s_mode_list == "off":
            _s_line = f"关（mode=off，{_s_src}；默认关）"
        else:
            _s_line = (f"{stranger_mode_label(_s_mode_list)}（mode={_s_mode_list}，{_s_src}；"
                       f"安静时段 {_s_cfg_list.get('quiet_start', '23:00')}–{_s_cfg_list.get('quiet_end', '07:00')}；"
                       f"冷却 {_s_cfg_list.get('cooldown_sec', 60)}s）")
        print(f"           陌生人播报: {_s_line}")
        print()
        return

    # ---- 计算服务列表 ----
    services = resolve_services(args)

    # ---- 手机网关（可选服务）：配置坏了/没装都只是「不启动」，绝不影响别的 ----
    _cfg_phone = load_phone_cfg()
    _want_phone = want_phone(args, _cfg_phone)
    _phone_url = phone_gateway_url(args, _cfg_phone, _want_phone)
    if _want_phone:
        try:
            _phone_args = ["phone/run_gateway.py"]
            if getattr(args, "stranger_mode", None):
                _phone_args += ["--stranger-mode", args.stranger_mode]
            services.append(Service(
                key="phone", name="PHONE", cwd=ROOT,
                python=SNN_PYTHON,
                args=_phone_args,
                log_file="phone.log",
                # 手机不是关键路径：绝不能因为它起得慢把 Controller 拖住
                ready_port=None,
            ))
        except Exception as e:
            _want_phone = False
            _phone_url = ""
            print(f"[Launcher] 手机网关没起成（不影响其它服务）: "
                  f"{type(e).__name__}: {e}")

    ctrl_en = controller_enabled(services, args)
    _cfg_launcher = load_launcher_cfg()
    _want_tts = want_tts(args, _cfg_launcher)
    # 视觉模式三态（启动器设置）：on=强制开 / off=不自动开 / auto=模型支持就开
    _vision_mode = str((_cfg_launcher.get("llm") or {}).get("vision_mode") or "auto").lower()
    if _vision_mode == "on":
        args.vision_llm = True
    elif _vision_mode == "off":
        _ctrl_extra_no_vision = True
    _tts_voice = str((_cfg_launcher.get("tts") or {}).get("voice") or "")
    _tts_engine = str((_cfg_launcher.get("tts") or {}).get("engine") or "")
    ctrl_args = compute_ctrl_args(services, ctrl_en,
                                  vision_llm=args.vision_llm,
                                  tts_wanted=_want_tts,
                                  tts_voice=_tts_voice,
                                  tts_engine=_tts_engine,
                                  llm_cfg_ctx=(_cfg_launcher.get("llm") or {}),   # ★ 上下文
                                  phone_url=_phone_url)   # ★ 手机网关
    if locals().get("_ctrl_extra_no_vision"):
        ctrl_args.append("--no-vision-auto")

    # 打印总结
    enabled_keys = {s.key for s in services if s.enabled}
    print()
    print(f"[Launcher] 启用的服务: {sorted(enabled_keys)}")
    if ctrl_en:
        print(f"[Launcher] Controller 参数: {' '.join(_mask_secret_args(ctrl_args)) or '(订阅全部)'}")
    else:
        print(f"[Launcher] Controller: 不启动")
    print(f"[Launcher] 语音播报: {'开（Controller 自启 ' + _tts_engine_label(_cfg_launcher) + ' worker）' if _want_tts else '关（--no-tts）'}")
    if _want_phone:
        print(f"[Launcher] 手机网关: 开（面板 http://127.0.0.1:{_cfg_phone.get('port', 8099)}/，"
              f"接手机推送 0.0.0.0:{_cfg_phone.get('push_port', 8930)}）")
    else:
        print("[Launcher] 手机网关: 关（config/phone.json 的 enabled，或 --no-phone）")
    print(f"[Launcher] 视觉模式: {_vision_mode}")
    _stranger_cfg = stranger_cfg_from_phone(_cfg_phone)
    _stranger_mode = effective_stranger_mode(args, _cfg_phone)
    if not _want_phone:
        print("[Launcher] 陌生人播报: 关（手机网关没启动）")
    elif _stranger_mode == "off":
        print("[Launcher] 陌生人播报: 关（mode=off，默认关；可加 --stranger-mode notify|speak 开启）")
    else:
        _s_src = "命令行 --stranger-mode" if getattr(args, "stranger_mode", None) else "config/phone.json"
        _q_on = bool(_stranger_cfg.get("quiet_enabled", True))
        _q_txt = (f"{_stranger_cfg.get('quiet_start', '23:00')}–{_stranger_cfg.get('quiet_end', '07:00')}"
                  if _q_on else "关")
        print(f"[Launcher] 陌生人播报: {stranger_mode_label(_stranger_mode)}"
              f"（mode={_stranger_mode}，{_s_src}；安静时段 {_q_txt}；冷却 {_stranger_cfg.get('cooldown_sec', 60)}s）")
    _hive_svc = next((s for s in services if s.key == "hive"), None)
    if _hive_svc is None:
        print("[Launcher] 蜂群: 未列入本次启动")
    elif not _hive_svc.enabled:
        print("[Launcher] 蜂群: 关（--only / --disable 或 config/launcher.json）")
    else:
        _howner = Launcher._hive_owner()
        if _howner is not None:
            _hp, (_hpid, _hname, _hcmd) = _howner
            if Launcher._is_hive_cmdline(_hname, _hcmd):
                print(f"[Launcher] 蜂群: 已在运行（pid={_hpid}，端口 {_hp}），不再重复启动")
            else:
                print(f"[Launcher] 蜂群: [WARN] 端口 {_hp} 被别的程序占用（pid={_hpid}），本次跳过")
        elif not HIVE_IDENTITY_PATH.is_file():
            print("[Launcher] 蜂群: 跳过（缺 hive_data\\identity.json，先双击『启动蜂群.bat』初始化）")
        else:
            print(f"[Launcher] 蜂群: 开（主端口 {HIVE_MAIN_PORT} / 管理页 {HIVE_ADMIN_PORT} / UDP {HIVE_DISCOVERY_PORT}）")
    # ---- 显存预警（模型 + 投影器 + 草稿 与 CV 同开时）----
    try:
        _llm = _cfg_launcher.get("llm") or {}
        _need = 0.0
        for _k in ("model_path", "mmproj_path", "draft_path"):
            _p = str(_llm.get(_k) or "").strip()
            if _p and Path(_p).is_file():
                _need += Path(_p).stat().st_size / (1024 ** 3)
        _need += 0.09
        _cv_on = "cv" in {s.key for s in services if s.enabled}
        if _need > 0.5 and _cv_on and _need > 3.04:
            print()
            print("[Launcher] ⚠ 显存预警：这个模型约需 "
                  f"{_need:.2f} GB，而可用约 3.04 GB（含 CV）。")
            print("[Launcher]   与 CV/表情同开可能抢显存 → 建议换小模型，或在启动器里关掉 CV。")
            print()
    except Exception:
        pass
    if args.vision_llm:
        print(f"[Launcher] 视觉 LLM 模式: 已启用")
        print(f"[Launcher]   -> Controller 会通知 CV 服务禁用 YOLO/annotator/affect")
        print(f"[Launcher]   -> 提醒：LLM 服务需你手动用 launcher.py 启动视觉模型")
    print()

    # ---- DRY-RUN：只显示最终命令，不创建进程/线程 ----
    if args.dry_run:
        all_svcs = list(services)
        if ctrl_en:
            all_svcs.append(Service(
                key="ctrl", name="CTRL", cwd=ROOT / "Controller",
                python=SNN_PYTHON,
                args=["run_controller.py"] + ctrl_args,
            ))
        print("[Launcher] [DRY-RUN] 最终命令:")
        for svc in all_svcs:
            if svc.enabled:
                command = subprocess.list2cmdline(_mask_secret_args(svc.full_cmd()))
                print(f"[Launcher] [DRY-RUN] {svc.key}: {command}")
        print()
        return

    # ---- 构造 Launcher ----
    launcher = Launcher(
        services,
        ctrl_args=ctrl_args,
        quiet=args.quiet,
        enable_ctrl=ctrl_en,
    )

    # 可选：自动开 ASR 会话
    if args.asr_source and "asr" in enabled_keys:
        _start_asr_session(args.asr_source, args.asr_language,
                           wait_before=6.0)

    launcher.start_all()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[Launcher] 已中断")