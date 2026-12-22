#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""OBS 虚拟摄像头桥：手机摄像头 → OBS Virtual Camera。

做法（M5–M10 / M13）：
  - OBS 可执行文件按 S5 顺序探测（注册表 DisplayIcon → UninstallString →
    InstallLocation → D:\\OBS\\... → C:\\Program Files\\obs-studio\\...）；
    vcam_registered 只查注册表 CLSID，不用 Get-PnpDevice。
  - 专用配置：basic\\profiles\\phone-assistant\\basic.ini +
    basic\\scenes\\phone-assistant.json（浏览器源指向
    http://127.0.0.1:<webui端口>/streamtest/camera.html）。
  - 只在虚拟摄像头开启期间把 plugin_config\\obs-websocket\\config.json 的
    server_enabled 写 true；首次改前备份 user.ini 与 config.json 到
    .dsh-dev\\backup-20261220-virtualdev\\obs\\。OBS 完全退出后写回 false，
    并还原 user.ini [Basic] 的 4 个键。
  - 启动：obs64.exe --profile phone-assistant --collection phone-assistant
    --scene 手机摄像头 --minimize-to-tray --disable-missing-files-check
    --disable-updater --startvirtualcam（端口被占时加 --websocket_port）。
  - websockets.sync.client.connect + obs-websocket v5（Hello/Identify/
    Identified/Request/RequestResponse）；口令不打印、不进 status/日志。
  - ctypes Job Object（KILL_ON_JOB_CLOSE）保证 Controller 强杀时 OBS 跟着退；
    停止=StopVirtualCam → 短暂停 → 硬结束 OBS（proc.terminate / TerminateProcess，
    3s 后仍活着再 taskkill /F /PID）→ 清 <config_dir>\.sentinel；不用 WM_CLOSE
    / taskkill /PID 无 /F（OBS 32.1.0 收到 WM_CLOSE 退出会崩）。启动前也清旧 .sentinel。
  - 启动等待：连上 obs-websocket（Identified）后每 150–250ms 轮询
    GetVirtualCamStatus，207/NotReady/连接重置一律可重试（不杀 OBS）；
    就绪后若 outputActive=false 再 StartVirtualCam，确认 true 才算成功。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_BACKUP_DIR = (
    _PROJECT_ROOT / ".dsh-dev" / "backup-20261220-virtualdev" / "obs"
)

_OBS_CLSID = "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"
_OBS_CLSID_KEY = r"SOFTWARE\Classes\CLSID" + "\\" + _OBS_CLSID
_OBS_CLSID_WOW_KEY = r"SOFTWARE\Classes\WOW6432Node\CLSID" + "\\" + _OBS_CLSID
_OBS_UNINSTALL_KEYS = (
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\OBS Studio",
)
_OBS_PATH_FALLBACKS = (
    r"D:\OBS\obs-studio\bin\64bit\obs64.exe",
    r"C:\Program Files\obs-studio\bin\64bit\obs64.exe",
)

_PROFILE_NAME = "phone-assistant"
_SCENE_NAME = "手机摄像头"
_SOURCE_NAME = "手机摄像头画面"
_PREV_VER = 536936448
_CANVAS_UUID = "6c69626f-6273-4c00-9d88-c5136d61696e"
_START_TIMEOUT = 36.0          # 启动总预算：端口等待 + 就绪轮询（35–40s）
_READY_POLL_TIMEOUT = 9.0      # ws 连上后的业务就绪轮询上限（8–10s）
_READY_POLL_INTERVAL = 0.2     # 就绪轮询间隔（150–250ms）
_STOP_PAUSE = 0.8              # StopVirtualCam 后短暂停（0.5–1s）再硬结束 OBS
_STOP_WAIT = 3.0               # proc.terminate() 后等退出（proc.wait(3)）
_STOP_FORCE_WAIT = 1.5         # taskkill /F /PID 兜底后再等
_START_FINAL_WAIT = 12.0       # start() 等 worker 结束的额外余量（清理用）
_NOT_READY_CODE = 207          # obs-websocket RequestStatus::NotReady
_BASIC_KEYS = ("Profile", "ProfileDir", "SceneCollection", "SceneCollectionFile")


def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _obs_cfg_dir() -> Path:
    override = (os.environ.get("VIRTUALIO_OBS_CONFIG_DIR") or "").strip().strip('"')
    if override:
        return Path(override)
    appdata = (os.environ.get("APPDATA") or "").strip()
    if appdata:
        return Path(appdata) / "obs-studio"
    return Path.home() / "AppData" / "Roaming" / "obs-studio"


def _backup_dir() -> Path:
    override = (os.environ.get("VIRTUALIO_OBS_BACKUP_DIR") or "").strip().strip('"')
    if override:
        return Path(override)
    return _DEFAULT_BACKUP_DIR


# ============================================================
# 注册表 / 路径探测（S5）
# ============================================================

def _reg_read(root, subkey: str, name: str) -> str:
    try:
        import winreg
    except Exception:
        return ""
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as k:
            val, _typ = winreg.QueryValueEx(k, name)
            return str(val or "")
    except Exception:
        return ""


def _reg_exists(root, subkey: str) -> bool:
    try:
        import winreg
    except Exception:
        return False
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ):
            return True
    except Exception:
        return False


def _clean_icon_path(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 0:
            s = s[1:end]
    else:
        import re
        s = re.sub(r",\s*-?\d+\s*$", "", s).strip()
    return s.strip().strip('"')


def _uninstall_dir_candidate(raw: str) -> str:
    s = (raw or "").strip().strip('"')
    if not s:
        return ""
    if not s.lower().endswith(".exe"):
        s = s.split()[0].strip('"')
    try:
        return str(Path(s).parent / "bin" / "64bit" / "obs64.exe")
    except Exception:
        return ""


def find_obs_exe() -> str:
    """按 S5 固定顺序找 obs64.exe；找不到返回空串。"""
    try:
        import winreg
        root = winreg.HKEY_LOCAL_MACHINE
        have_reg = True
    except Exception:
        root = None
        have_reg = False
    if have_reg:
        for subkey in _OBS_UNINSTALL_KEYS:
            cand = _clean_icon_path(_reg_read(root, subkey, "DisplayIcon"))
            if cand and Path(cand).is_file():
                return str(Path(cand))
            cand = _uninstall_dir_candidate(_reg_read(root, subkey, "UninstallString"))
            if cand and Path(cand).is_file():
                return str(Path(cand))
            loc = _reg_read(root, subkey, "InstallLocation").strip().strip('"')
            if loc:
                cand = Path(loc) / "bin" / "64bit" / "obs64.exe"
                if cand.is_file():
                    return str(cand)
    for p in _OBS_PATH_FALLBACKS:
        if Path(p).is_file():
            return p
    return ""


def is_vcam_registered() -> bool:
    """只查注册表 CLSID（不用 Get-PnpDevice）。"""
    try:
        import winreg
        root = winreg.HKEY_LOCAL_MACHINE
    except Exception:
        return False
    for key in (_OBS_CLSID_KEY, _OBS_CLSID_WOW_KEY):
        if _reg_exists(root, key):
            return True
    return False


# ============================================================
# 进程 / 端口小工具
# ============================================================

def _obs_pids() -> list:
    try:
        import psutil
    except Exception:
        return []
    pids = []
    try:
        for p in psutil.process_iter(["pid", "name"]):
            try:
                info = p.info
                name = str(info.get("name") or "").strip().lower()
                if name in ("obs64.exe", "obs64"):
                    pids.append(int(info.get("pid")))
            except Exception:
                continue
    except Exception:
        pass
    return pids


def _pid_is_alive_obs(pid) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    try:
        import psutil
        p = psutil.Process(pid)
        if not p.is_running():
            return False
        return str(p.name() or "").strip().lower() in ("obs64.exe", "obs64")
    except Exception:
        return False


def _proc_alive(proc, pid=None) -> bool:
    """优先用 Popen.poll() 判活；没有 proc 时才按 obs64 进程名查 pid。"""
    if proc is not None:
        try:
            return proc.poll() is None
        except Exception:
            pass
    if pid is None:
        try:
            pid = getattr(proc, "pid", 0)
        except Exception:
            pid = 0
    try:
        p = int(pid or 0)
    except Exception:
        p = 0
    if p <= 0:
        return False
    return _pid_is_alive_obs(p)


def _wait_proc_exit(proc, pid, timeout: float) -> bool:
    """等进程退出，最多 timeout 秒；已退出返回 True。"""
    end = time.monotonic() + max(0.0, float(timeout))
    while True:
        if not _proc_alive(proc, pid):
            return True
        remain = end - time.monotonic()
        if remain <= 0:
            return False
        if proc is not None:
            try:
                proc.wait(timeout=min(0.25, remain))
                if proc.poll() is not None:
                    return True
            except Exception:
                pass
        else:
            time.sleep(min(0.2, remain))


def _taskkill_force(pid) -> bool:
    """Windows 强制结束：taskkill /F /PID <pid>（仅在 terminate 后仍活着时兜底）。"""
    if os.name != "nt":
        return False
    try:
        p = int(pid)
    except Exception:
        return False
    cmd = ["taskkill", "/F", "/PID", str(p)]
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "timeout": 5.0,
    }
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
    if flags:
        kwargs["creationflags"] = flags
    try:
        r = subprocess.run(cmd, **kwargs)
        return int(getattr(r, "returncode", 1)) == 0
    except Exception:
        return False


def _terminate_proc(proc, pid) -> None:
    """硬结束（TerminateProcess）：优先 Popen.terminate()，没有 proc 时按 pid 用 psutil。"""
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        return
    try:
        p = int(pid or 0)
        if p > 0 and _pid_is_alive_obs(p):
            import psutil
            psutil.Process(p).terminate()
    except Exception:
        pass


def _force_kill_proc(proc, pid, wait_s: float = 3.0) -> bool:
    """硬结束 OBS：terminate（TerminateProcess）→ 等 wait_s → 仍活着
    taskkill /F /PID → 最后 kill 兜底。返回是否已退出。

    注意：不调用 taskkill /PID（无 /F）、不发 WM_CLOSE —— OBS 32.1.0 收到
    WM_CLOSE 退出会崩（c0000005，QA 第 2 轮实测 4/5）。
    """
    pid_i = 0
    try:
        pid_i = int(pid or 0)
    except Exception:
        pid_i = 0
    if proc is not None and not pid_i:
        try:
            pid_i = int(getattr(proc, "pid", 0) or 0)
        except Exception:
            pid_i = 0
    if not _proc_alive(proc, pid_i):
        return True
    _terminate_proc(proc, pid_i)
    if _wait_proc_exit(proc, pid_i, wait_s):
        return True
    # terminate 后还活着：taskkill /F /PID
    if os.name == "nt" and pid_i:
        _taskkill_force(pid_i)
    if _wait_proc_exit(proc, pid_i, _STOP_FORCE_WAIT):
        return True
    # 最终兜底 kill
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
    else:
        try:
            p = int(pid_i or 0)
            if p > 0 and _pid_is_alive_obs(p):
                import psutil
                psutil.Process(p).kill()
        except Exception:
            pass
    return _wait_proc_exit(proc, pid_i, 1.0)


def _tcp_open(host: str, port: int, timeout: float = 0.5) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(float(timeout))
        s.connect((host, int(port)))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def _port_in_use(port: int) -> bool:
    """端口是否已被监听/占用（同时用 connect + bind 两种方式判，Windows 上更稳）。"""
    try:
        port = int(port)
    except Exception:
        return True
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.15)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return True
    except Exception:
        pass
    finally:
        try:
            s.close()
        except Exception:
            pass
    for addr in ("0.0.0.0", "127.0.0.1"):
        s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s2.bind((addr, port))
        except OSError:
            return True
        finally:
            try:
                s2.close()
            except Exception:
                pass
    return False


def _pick_ws_port(preferred: int):
    """返回 (port, overridden)。端口被占则换一个空闲端口。"""
    p = int(preferred or 4455)
    if not _port_in_use(p):
        return p, False
    s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s2.bind(("0.0.0.0", 0))
        free = int(s2.getsockname()[1])
    finally:
        s2.close()
    return free, True


# ============================================================
# INI / JSON 小工具
# ============================================================

def _ini_section_values(text: str, section: str) -> dict:
    out = {}
    cur = None
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    for line in norm.split("\n"):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1].strip()
            continue
        if cur is not None and cur.lower() == section.lower() and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _write_bytes_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_bytes(raw)
    os.replace(str(tmp), str(path))
# ============================================================
# obs-websocket v5 最小客户端（M13）
# ============================================================

class _ObsWsError(RuntimeError):
    pass


class _ObsStartAbort(Exception):
    pass


class _ObsStartError(Exception):
    pass


class _ObsWsRequestError(_ObsWsError):
    """obs-websocket 某条请求返回 requestStatus.result=false（带 code/comment）。"""

    def __init__(self, message, code=0, comment="", request_type=""):
        super().__init__(message)
        try:
            self.code = int(code or 0)
        except Exception:
            self.code = 0
        self.comment = str(comment or "")
        self.request_type = str(request_type or "")


def _is_not_ready_error(exc) -> bool:
    """是否为 OBS 还没就绪（207 / NotReady / not ready 注释），可重试。"""
    if isinstance(exc, _ObsWsRequestError):
        if int(getattr(exc, "code", 0) or 0) == _NOT_READY_CODE:
            return True
        if "not ready" in str(getattr(exc, "comment", "") or "").lower():
            return True
    msg = str(exc).lower()
    return ("not ready" in msg) or ("not_ready" in msg)


def _human_obs_error(exc) -> str:
    """把内部异常翻译成面向用户的纯中文短句（绝不把英文原因透给用户）。"""
    if isinstance(exc, _ObsWsRequestError):
        if _is_not_ready_error(exc):
            return "OBS 还没准备好，请重试"
        return "OBS 拒绝了启动请求，请重试"
    if isinstance(exc, _ObsWsError):
        msg = str(exc)
        if "缺少 websockets" in msg:
            return msg
        if "超时" in msg:
            return "连接 OBS 控制端口超时，请重试"
        return "与 OBS 控制端口通信失败，请重试"
    return "OBS 启动失败，请稍后重试"


def _ws_auth_value(password: str, salt: str, challenge: str) -> str:
    secret = base64.b64encode(
        hashlib.sha256((password + salt).encode("utf-8")).digest()
    ).decode("ascii")
    return base64.b64encode(
        hashlib.sha256((secret + challenge).encode("utf-8")).digest()
    ).decode("ascii")


class _ObsWsClient:
    """websockets.sync.client + obs-websocket v5 握手与请求。"""

    def __init__(self, host: str, port: int, password: str = ""):
        self.host = host
        self.port = int(port)
        self._password = password or ""
        self._ws = None
        self._request_id = 0

    def connect(self, open_timeout: float = 5.0):
        try:
            from websockets.sync.client import connect
        except Exception:
            raise _ObsWsError("缺少 websockets 组件（不要动 venv 里的包）")
        url = f"ws://{self.host}:{self.port}"
        try:
            self._ws = connect(url, open_timeout=float(open_timeout), proxy=None)
        except Exception as e:
            raise _ObsWsError(f"OBS 控制端口连接失败（{type(e).__name__}）")
        try:
            hello = self._recv_json(timeout=float(open_timeout))
            if int(hello.get("op", -1)) != 0:
                raise _ObsWsError("OBS 握手异常（没有收到 Hello）")
            d = hello.get("d") or {}
            auth_info = d.get("authentication") or {}
            identify = {"rpcVersion": 1, "eventSubscriptions": 0}
            if auth_info and self._password:
                salt = str(auth_info.get("salt") or "")
                challenge = str(auth_info.get("challenge") or "")
                identify["authentication"] = _ws_auth_value(
                    self._password, salt, challenge
                )
            self._send_json({"op": 1, "d": identify})
            while True:
                msg = self._recv_json(timeout=float(open_timeout))
                op = int(msg.get("op", -1))
                if op == 2:
                    break
                if op == 7:
                    continue
                raise _ObsWsError("OBS 握手异常（未收到 Identified）")
            return self
        except Exception:
            self.close()
            raise
    def _send_json(self, obj: dict):
        try:
            self._ws.send(json.dumps(obj, ensure_ascii=False))
        except Exception as e:
            raise _ObsWsError(f"OBS 控制连接发送失败（{type(e).__name__}）")

    def _recv_json(self, timeout: float = 5.0) -> dict:
        try:
            raw = self._ws.recv(timeout=float(timeout))
        except Exception as e:
            raise _ObsWsError(f"OBS 控制连接等待超时（{type(e).__name__}）")
        try:
            obj = json.loads(raw)
        except Exception:
            raise _ObsWsError("OBS 控制消息格式不对")
        if not isinstance(obj, dict):
            raise _ObsWsError("OBS 控制消息格式不对")
        return obj

    def request(self, request_type: str, request_data: dict = None,
                timeout: float = 5.0) -> dict:
        self._request_id += 1
        rid = f"req-{self._request_id}"
        d = {"requestType": request_type, "requestId": rid}
        if request_data:
            d["requestData"] = request_data
        self._send_json({"op": 6, "d": d})
        deadline = time.monotonic() + float(timeout)
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise _ObsWsError("OBS 请求超时")
            msg = self._recv_json(timeout=remain)
            if int(msg.get("op", -1)) != 7:
                continue
            rd = msg.get("d") or {}
            if str(rd.get("requestId") or "") != rid:
                continue
            status = rd.get("requestStatus") or {}
            if not bool(status.get("result")):
                comment = str(status.get("comment") or "")
                try:
                    code = int(status.get("code") or 0)
                except Exception:
                    code = 0
                raise _ObsWsRequestError(
                    "OBS 拒绝了请求：" + (comment or request_type),
                    code=code,
                    comment=comment,
                    request_type=request_type,
                )
            data = rd.get("responseData")
            return data if isinstance(data, dict) else {}

    def close(self):
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def __enter__(self):
        return self.connect()

    def __exit__(self, *_a):
        self.close()
# ============================================================
# ObsBridge
# ============================================================

class ObsBridge:
    """OBS 虚拟摄像头的探测 / 配置 / 启动 / 停止 / 还原。"""

    def __init__(self):
        self._state_lock = threading.Lock()
        self._cfg_lock = threading.RLock()

        self._webui_port = 8095
        self._pid = None
        self._proc = None
        self._vcam_active = False
        self._starting = False
        self._error = ""
        self._prepared = False
        self._ws_port = 0
        self._start_thread = None
        self._start_holder = None
        self._stop_requested = threading.Event()
        self._job_handle = None
        self._cleanup_running = False

    # ------------------------------------------------------------------
    # 基础设置
    # ------------------------------------------------------------------
    def set_webui_port(self, port) -> None:
        try:
            p = int(port or 0)
        except Exception:
            p = 0
        if p > 0:
            self._webui_port = p

    def config_dir(self) -> Path:
        return _obs_cfg_dir()

    def backup_dir(self) -> Path:
        return _backup_dir()

    def _ws_config_path(self) -> Path:
        return self.config_dir() / "plugin_config" / "obs-websocket" / "config.json"

    def _user_ini_path(self) -> Path:
        return self.config_dir() / "user.ini"

    # ------------------------------------------------------------------
    # 配置准备 / 还原
    # ------------------------------------------------------------------
    def _read_ws_config(self) -> dict:
        p = self._ws_config_path()
        if not p.is_file():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as e:
            raise ValueError(f"obs-websocket 配置不是合法 JSON：{type(e).__name__}")
        if not isinstance(data, dict):
            raise ValueError("obs-websocket 配置不是 JSON 对象")
        return data

    def _write_json_atomic(self, path: Path, data: dict, newline: str = "\n") -> None:
        text = json.dumps(data, ensure_ascii=False, indent=2)
        raw = text.replace("\n", newline).encode("utf-8")
        _write_bytes_atomic(path, raw)

    def _backup_once(self, src: Path, dst_name: str) -> None:
        if not src.is_file():
            return
        bdir = self.backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        dst = bdir / dst_name
        if dst.exists():
            return
        shutil.copy2(str(src), str(dst))

    def _read_reference_video_section(self, cfg_dir: Path) -> dict:
        defaults = {
            "BaseCX": "1280",
            "BaseCY": "720",
            "OutputCX": "1280",
            "OutputCY": "720",
            "FPSType": "0",
            "FPSCommon": "30",
            "FPSInt": "30",
            "FPSNum": "30",
            "FPSDen": "1",
            "ScaleType": "bicubic",
            "ColorFormat": "NV12",
            "ColorSpace": "709",
            "ColorRange": "Partial",
            "SdrWhiteLevel": "300",
            "HdrNominalPeakLevel": "1000",
        }
        ref = cfg_dir / "basic" / "profiles" / "未命名" / "basic.ini"
        if not ref.is_file():
            return defaults
        try:
            text = ref.read_text(encoding="utf-8-sig")
        except Exception:
            return defaults
        vals = _ini_section_values(text, "Video")
        out = {}
        for k in vals:
            out[k] = vals[k]
        for k, v in defaults.items():
            out.setdefault(k, v)
        return out

    def _build_scene_collection(self, port: int) -> dict:
        scene_uuid = str(uuid.uuid4())
        source_uuid = str(uuid.uuid4())
        url = f"http://127.0.0.1:{int(port)}/streamtest/camera.html"
        source = {
            "prev_ver": _PREV_VER,
            "name": _SOURCE_NAME,
            "uuid": source_uuid,
            "id": "browser_source",
            "versioned_id": "browser_source",
            "settings": {
                "url": url,
                "css": "",
                "width": 1280,
                "height": 720,
                "fps": 30,
                "fps_custom": False,
                "shutdown": False,
                "restart_when_active": False,
                "webpage_control_level": 0,
                "reroute_audio": False,
                "local_file": False,
            },
            "mixers": 0,
            "sync": 0,
            "flags": 0,
            "volume": 1.0,
            "balance": 0.5,
            "enabled": True,
            "muted": False,
            "push-to-mute": False,
            "push-to-mute-delay": 0,
            "push-to-talk": False,
            "push-to-talk-delay": 0,
            "hotkeys": {},
            "deinterlace_mode": 0,
            "deinterlace_field_order": 0,
            "monitoring_type": 0,
            "private_settings": {},
        }
        item = {
            "name": _SOURCE_NAME,
            "source_uuid": source_uuid,
            "visible": True,
            "locked": False,
            "rot": 0.0,
            "scale_ref": {"x": 1280.0, "y": 720.0},
            "align": 5,
            "bounds_type": 0,
            "bounds_align": 0,
            "bounds_crop": False,
            "crop_left": 0,
            "crop_top": 0,
            "crop_right": 0,
            "crop_bottom": 0,
            "id": 1,
            "group_item_backup": False,
            "pos": {"x": 0.0, "y": 0.0},
            "pos_rel": {"x": -1.7777777910232544, "y": -1.0},
            "scale": {"x": 1.0, "y": 1.0},
            "scale_rel": {"x": 1.0, "y": 1.0},
            "bounds": {"x": 0.0, "y": 0.0},
            "bounds_rel": {"x": 0.0, "y": 0.0},
            "scale_filter": "disable",
            "blend_method": "default",
            "blend_type": "normal",
            "show_transition": {"duration": 300},
            "hide_transition": {"duration": 300},
            "private_settings": {},
        }
        scene_source = {
            "prev_ver": _PREV_VER,
            "name": _SCENE_NAME,
            "uuid": scene_uuid,
            "id": "scene",
            "versioned_id": "scene",
            "settings": {
                "id_counter": 2,
                "custom_size": False,
                "items": [item],
            },
            "mixers": 0,
            "sync": 0,
            "flags": 0,
            "volume": 1.0,
            "balance": 0.5,
            "enabled": True,
            "muted": False,
            "push-to-mute": False,
            "push-to-mute-delay": 0,
            "push-to-talk": False,
            "push-to-talk-delay": 0,
            "hotkeys": {
                "OBSBasic.SelectScene": [],
                "libobs.show_scene_item.1": [],
                "libobs.hide_scene_item.1": [],
            },
            "deinterlace_mode": 0,
            "deinterlace_field_order": 0,
            "monitoring_type": 0,
            "canvas_uuid": _CANVAS_UUID,
            "private_settings": {},
        }
        return {
            "name": _PROFILE_NAME,
            "sources": [source, scene_source],
            "groups": [],
            "scene_order": [{"name": _SCENE_NAME}],
            "current_scene": _SCENE_NAME,
            "current_program_scene": _SCENE_NAME,
            "canvases": [],
            "current_transition": "淡入淡出",
            "transition_duration": 300,
            "transitions": [],
            "quick_transitions": [
                {"name": "直接切换", "duration": 300, "hotkeys": [],
                 "id": 1, "fade_to_black": False},
                {"name": "淡入淡出", "duration": 300, "hotkeys": [],
                 "id": 2, "fade_to_black": False},
                {"name": "淡入淡出", "duration": 300, "hotkeys": [],
                 "id": 3, "fade_to_black": True},
            ],
            "saved_projectors": [],
            "preview_locked": False,
            "scaling_enabled": False,
            "scaling_level": -12,
            "scaling_off_x": 0.0,
            "scaling_off_y": 0.0,
            "virtual-camera": {"type2": 3},
            "modules": {
                "scripts-tool": [],
                "output-timer": {
                    "streamTimerHours": 0,
                    "streamTimerMinutes": 0,
                    "streamTimerSeconds": 30,
                    "recordTimerHours": 0,
                    "recordTimerMinutes": 0,
                    "recordTimerSeconds": 30,
                    "autoStartStreamTimer": False,
                    "autoStartRecordTimer": False,
                    "pauseRecordTimer": True,
                },
                "auto-scene-switcher": {
                    "interval": 300,
                    "non_matching_scene": "",
                    "switch_if_not_matching": False,
                    "active": False,
                    "switches": [],
                },
                "captions": {
                    "source": "",
                    "enabled": False,
                    "lang_id": 2052,
                    "provider": "mssapi",
                },
            },
            "resolution": {"x": 1280, "y": 720},
            "version": 2,
        }
    def prepare_obs_config(self, webui_port=None) -> dict:
        """生成 phone-assistant profile/scene；只在开启期间打开 websocket；首次备份。"""
        with self._cfg_lock:
            if webui_port:
                self.set_webui_port(webui_port)
            cfg_dir = self.config_dir()
            user_ini = self._user_ini_path()
            ws_cfg_path = self._ws_config_path()

            # 改任何文件之前先备份（存在即不覆盖 = 只第一次）
            self._backup_once(user_ini, "user.ini")
            self._backup_once(ws_cfg_path, "obs-websocket-config.json")

            # 1) basic.ini
            prof_dir = cfg_dir / "basic" / "profiles" / _PROFILE_NAME
            prof_dir.mkdir(parents=True, exist_ok=True)
            video = self._read_reference_video_section(cfg_dir)
            video.update({
                "BaseCX": "1280",
                "BaseCY": "720",
                "OutputCX": "1280",
                "OutputCY": "720",
                "FPSCommon": "30",
            })
            lines = ["[General]", f"Name={_PROFILE_NAME}", "", "[Video]"]
            for k, v in video.items():
                lines.append(f"{k}={v}")
            lines += ["", "[Audio]", "SampleRate=48000", "ChannelSetup=Stereo"]
            basic_raw = ("\n".join(lines) + "\n").encode("utf-8")
            _write_bytes_atomic(prof_dir / "basic.ini", basic_raw)

            # 2) scene collection json（每次按当前 WebUI 端口重写）
            scene_dir = cfg_dir / "basic" / "scenes"
            scene_dir.mkdir(parents=True, exist_ok=True)
            scene_obj = self._build_scene_collection(self._webui_port)
            self._write_json_atomic(
                scene_dir / f"{_PROFILE_NAME}.json", scene_obj, newline="\n"
            )

            # 3) websocket config：口令沿用现有；只在虚拟摄像头开启期间为 true
            ws_cfg = self._read_ws_config()
            if not ws_cfg:
                ws_cfg = {
                    "alerts_enabled": False,
                    "auth_required": True,
                    "first_load": False,
                    "server_enabled": False,
                    "server_password": "",
                    "server_port": 4455,
                }
            password = str(ws_cfg.get("server_password") or "")
            if not password:
                ws_cfg["server_password"] = secrets.token_urlsafe(12)
            if not ws_cfg.get("server_port"):
                ws_cfg["server_port"] = 4455
            ws_cfg["auth_required"] = True
            ws_cfg["server_enabled"] = True
            self._write_json_atomic(ws_cfg_path, ws_cfg, newline="\r\n")
            with self._state_lock:
                self._prepared = True
            return {"ok": True, "config_dir": str(cfg_dir),
                    "profile": _PROFILE_NAME}

    def _set_server_enabled(self, enabled: bool) -> bool:
        ws_cfg_path = self._ws_config_path()
        if not ws_cfg_path.is_file():
            return False
        try:
            ws_cfg = self._read_ws_config()
        except Exception:
            return False
        if not ws_cfg:
            return False
        if ws_cfg.get("server_enabled") is bool(enabled):
            return False
        ws_cfg["server_enabled"] = bool(enabled)
        self._write_json_atomic(ws_cfg_path, ws_cfg, newline="\r\n")
        return True

    def _restore_user_ini_basic(self) -> bool:
        backup = self.backup_dir() / "user.ini"
        cur = self._user_ini_path()
        if not backup.is_file() or not cur.is_file():
            return False
        try:
            btext = backup.read_bytes().decode("utf-8-sig")
        except Exception:
            return False
        bvals = _ini_section_values(btext, "Basic")
        want = {k: bvals[k] for k in _BASIC_KEYS if k in bvals}
        if not want:
            return False
        try:
            craw = cur.read_bytes()
        except Exception:
            return False
        has_bom = craw.startswith(b"\xef\xbb\xbf")
        ctext = craw.decode("utf-8-sig")
        eol = "\r\n" if "\r\n" in ctext else "\n"
        trailing = ctext.endswith("\n")
        norm = ctext.replace("\r\n", "\n").replace("\r", "\n")
        lines = norm.split("\n")
        if trailing and lines and lines[-1] == "":
            lines.pop()

        start = None
        for i, line in enumerate(lines):
            if line.strip().lower() == "[basic]":
                start = i
                break
        if start is None:
            lines.append("[Basic]")
            for k in _BASIC_KEYS:
                if k in want:
                    lines.append(f"{k}={want[k]}")
        else:
            end = len(lines)
            for j in range(start + 1, len(lines)):
                s = lines[j].strip()
                if s.startswith("[") and s.endswith("]"):
                    end = j
                    break
            seen = set()
            for j in range(start + 1, end):
                line = lines[j]
                if "=" not in line:
                    continue
                k = line.split("=", 1)[0].strip()
                if k in want:
                    lines[j] = f"{k}={want[k]}"
                    seen.add(k)
            insert_at = end
            for k in _BASIC_KEYS:
                if k in want and k not in seen:
                    lines.insert(insert_at, f"{k}={want[k]}")
                    insert_at += 1

        out = eol.join(lines)
        if trailing:
            out += eol
        raw = out.encode("utf-8")
        if has_bom:
            raw = b"\xef\xbb\xbf" + raw
        if raw == craw:
            return True
        _write_bytes_atomic(cur, raw)
        return True

    def restore_after_stop(self) -> dict:
        """OBS 完全退出后：server_enabled 写回 false；user.ini [Basic] 4 键还原。"""
        with self._cfg_lock:
            changed_cfg = False
            try:
                changed_cfg = self._set_server_enabled(False)
            except Exception:
                changed_cfg = False
            restored_user = False
            try:
                restored_user = self._restore_user_ini_basic()
            except Exception:
                restored_user = False
            with self._state_lock:
                self._prepared = False
            return {
                "ok": True,
                "ws_config_updated": bool(changed_cfg),
                "user_ini_restored": bool(restored_user),
            }
    # ------------------------------------------------------------------
    # 崩溃标记 / 硬结束 OBS（V-B1 / fix2）
    # ------------------------------------------------------------------
    def _sentinel_path(self) -> Path:
        return self.config_dir() / ".sentinel"

    def _clean_sentinel_if_stale(self, force: bool = False) -> bool:
        """清理 OBS 异常退出留下的 .sentinel 崩溃标记（目录/文件两形态）。

        force=False（启动前）仅当 obs64 不在运行时才删，避免误伤正在跑的 OBS；
        force=True（停掉我们自己启动的 OBS 后）存在就删。返回是否删除。
        """
        p = self._sentinel_path()
        try:
            if not p.exists():
                return False
        except Exception:
            return False
        if not force and _obs_pids():
            return False
        try:
            if p.is_dir():
                shutil.rmtree(str(p))
            else:
                p.unlink()
        except Exception:
            return False
        try:
            print(f"{_ts()} [VirtualIO] 已清理 OBS 异常退出留下的崩溃标记（.sentinel）")
        except Exception:
            pass
        return True

    @staticmethod
    def _close_ws(ws):
        if ws is None:
            return
        try:
            ws.close()
        except Exception:
            pass

    @staticmethod
    def _try_stop_virtual_cam(ws):
        if ws is None:
            return
        try:
            ws.request("StopVirtualCam", timeout=1.5)
        except Exception:
            pass

    def _hard_stop_obs(self, pid, proc) -> bool:
        """硬结束助手启动的 OBS：proc.terminate()（TerminateProcess）→ wait(3s)
        → 仍活着 taskkill /F /PID → kill 兜底。返回是否已退出。

        不调用 taskkill /PID（无 /F）/ 不发 WM_CLOSE：OBS 32.1.0 收到 WM_CLOSE
        退出时会崩（QA 第 2 轮实测 4/5）。
        """
        try:
            pid = int(pid or 0)
        except Exception:
            pid = 0
        if proc is not None and not pid:
            try:
                pid = int(getattr(proc, "pid", 0) or 0)
            except Exception:
                pid = 0
        return _force_kill_proc(proc, pid, _STOP_WAIT)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def _ws_settings(self):
        cfg = self._read_ws_config()
        try:
            port = int(cfg.get("server_port") or 4455)
        except Exception:
            port = 4455
        pwd = str(cfg.get("server_password") or "")
        return port, pwd

    def is_running_or_starting(self) -> bool:
        with self._state_lock:
            if self._starting:
                return True
            pid = self._pid
        return bool(pid and _pid_is_alive_obs(pid))

    def status(self) -> dict:
        exe = find_obs_exe()
        vcam_reg = is_vcam_registered()
        pids = _obs_pids()
        with self._state_lock:
            pid = self._pid
            starting = self._starting
            active = self._vcam_active
            error = self._error
            prepared = self._prepared
        owned = bool(pid and (int(pid) in pids or _pid_is_alive_obs(pid)))
        if pid and not owned and not starting:
            with self._state_lock:
                if self._pid == pid:
                    self._pid = None
                    self._proc = None
                    self._vcam_active = False
                    if active:
                        self._error = "OBS 已退出（虚拟摄像头已停止）"
                    error = self._error
            if prepared:
                self._schedule_post_exit_cleanup()
        return {
            "obs_installed": bool(exe),
            "obs_exe": exe,
            "vcam_registered": bool(vcam_reg),
            "obs_running": bool(bool(pids) or owned),
            "owned": bool(owned),
            "vcam_active": bool(active and owned),
            "error": str(error or ""),
        }

    def _schedule_post_exit_cleanup(self):
        with self._state_lock:
            if self._cleanup_running:
                return
            self._cleanup_running = True

        def _run():
            try:
                self._close_job()
                with self._state_lock:
                    need = self._prepared
                if need:
                    try:
                        self.restore_after_stop()
                    except Exception:
                        pass
            finally:
                with self._state_lock:
                    self._prepared = False
                    self._cleanup_running = False

        threading.Thread(
            target=_run, daemon=True, name="VirtualIO-ObsRestore"
        ).start()

    # ------------------------------------------------------------------
    # 启动
    # ------------------------------------------------------------------
    def start(self) -> dict:
        # V-B3：每次 start 开始先清旧 error；被拒/失败时写入本次的中文原因
        with self._state_lock:
            self._error = ""

        exe = find_obs_exe()
        if not exe:
            msg = ("找不到 OBS Studio（请确认已安装 OBS，"
                   "或检查 D:\\OBS / C:\\Program Files）")
            with self._state_lock:
                self._error = msg
            return {"ok": False, "error": msg}
        if not is_vcam_registered():
            msg = "OBS 虚拟摄像头未注册（请先打开 OBS 点一次「启动虚拟摄像头」）"
            with self._state_lock:
                self._error = msg
            return {"ok": False, "error": msg}

        pids = _obs_pids()
        with self._state_lock:
            pid = self._pid
            starting = self._starting
            wait_holder = self._start_holder

        if pid and int(pid) in pids:
            if starting:
                return self._wait_start_result(wait_holder)
            return {"ok": True}
        if starting:
            return self._wait_start_result(wait_holder)
        if pids:
            msg = ("检测到 OBS 已经在运行。请先把 OBS 完全退出"
                   "（包括右下角托盘图标右键退出），再点开开关。")
            with self._state_lock:
                self._error = msg
            return {"ok": False, "error": msg}

        # 启动前删掉上次异常退出留下的 .sentinel（obs64 不在跑时才删）
        try:
            self._clean_sentinel_if_stale()
        except Exception:
            pass

        holder = {"done": threading.Event(), "result": None}
        with self._state_lock:
            if self._starting:
                holder = self._start_holder
                wait_only = True
            else:
                wait_only = False
                self._starting = True
                self._error = ""
                self._start_holder = holder
                self._stop_requested.clear()
        if wait_only:
            return self._wait_start_result(holder)

        try:
            self.prepare_obs_config(self._webui_port)
        except Exception as e:
            msg = "写 OBS 配置失败：请检查 OBS 配置目录是否可写"
            if isinstance(e, ValueError):
                msg = "写 OBS 配置失败：现有 obs-websocket 配置损坏，请先备份后删除它"
            with self._state_lock:
                self._starting = False
                self._error = msg
            holder["result"] = {"ok": False, "error": msg}
            try:
                holder["done"].set()
            except Exception:
                pass
            return {"ok": False, "error": msg}
        with self._state_lock:
            self._prepared = True
        t = threading.Thread(
            target=self._start_worker,
            args=(exe, holder),
            daemon=True,
            name="VirtualIO-ObsStart",
        )
        with self._state_lock:
            self._start_thread = t
        t.start()
        # V-B2：等本次启动出结论（成功/失败/超时）再返回；等待期间不持锁
        return self._wait_start_result(holder)

    def _wait_start_result(self, holder, timeout=None) -> dict:
        """等启动线程给出结论再返回（失败统一中文），不阻塞 status() 快照。"""
        if not isinstance(holder, dict):
            return {"ok": False, "error": "OBS 还没准备好，请重试"}
        done = holder.get("done")
        if done is None or not hasattr(done, "wait"):
            return {"ok": False, "error": "OBS 还没准备好，请重试"}
        limit = float(timeout if timeout is not None
                      else (_START_TIMEOUT + _START_FINAL_WAIT))
        if not done.wait(timeout=limit):
            self._stop_requested.set()
            return {"ok": False, "error": "OBS 启动超时，请重试"}
        res = holder.get("result")
        if isinstance(res, dict):
            out = {"ok": bool(res.get("ok"))}
            if not out["ok"]:
                out["error"] = str(res.get("error") or "OBS 启动失败，请重试")
            return out
        with self._state_lock:
            active = bool(self._vcam_active)
        return ({"ok": True} if active
                else {"ok": False, "error": "OBS 启动失败，请重试"})

    def _translate_worker_error(self, exc) -> str:
        return _human_obs_error(exc)

    def _wait_vcam_ready(self, ws_port: int, password: str, deadline: float):
        """连上 obs-websocket 并轮询到虚拟摄像头就绪且 outputActive=true。

        207/NotReady/连接重置都当可重试（不杀 OBS），超过就绪窗口才失败。
        返回可用的 _ObsWsClient；失败抛 _ObsStartError（中文）。
        """
        poll_end = min(float(deadline),
                       time.monotonic() + float(_READY_POLL_TIMEOUT))
        interval = float(_READY_POLL_INTERVAL)
        ws = None
        last_start_vcam_at = 0.0

        def _sleep_brief():
            remain = poll_end - time.monotonic()
            if remain > 0:
                time.sleep(min(interval, remain))

        try:
            while True:
                if self._stop_requested.is_set():
                    raise _ObsStartAbort()
                remain = poll_end - time.monotonic()
                if remain <= 0:
                    break
                if ws is None:
                    try:
                        client = _ObsWsClient("127.0.0.1", int(ws_port), password)
                        client.connect(open_timeout=min(3.0, max(0.3, remain)))
                        ws = client
                    except _ObsWsError as e:
                        if "缺少 websockets" in str(e):
                            raise _ObsStartError(
                                "缺少 websockets 组件（不要动 venv 里的包）"
                            )
                        ws = None
                        _sleep_brief()
                        continue
                    except Exception:
                        ws = None
                        _sleep_brief()
                        continue

                try:
                    data = ws.request(
                        "GetVirtualCamStatus",
                        timeout=min(2.5, max(0.5, poll_end - time.monotonic())),
                    )
                except _ObsWsRequestError as e:
                    if _is_not_ready_error(e):
                        # OBS 还没就绪（207）：连接是好的，稍后再问，不杀 OBS
                        _sleep_brief()
                        continue
                    self._close_ws(ws)
                    ws = None
                    raise _ObsStartError("OBS 拒绝了虚拟摄像头状态请求，请重试")
                except _ObsWsError:
                    # 连接重置 / 收发超时：断开重连后重试，不杀 OBS
                    self._close_ws(ws)
                    ws = None
                    _sleep_brief()
                    continue

                if bool(data.get("outputActive")):
                    return ws

                # 已就绪但虚拟摄像头未开启：StartVirtualCam，下一轮再确认 true
                now = time.monotonic()
                if now - last_start_vcam_at >= 0.8:
                    last_start_vcam_at = now
                    try:
                        ws.request(
                            "StartVirtualCam",
                            timeout=min(2.5, max(0.5, poll_end - time.monotonic())),
                        )
                    except _ObsWsRequestError as e:
                        if not _is_not_ready_error(e):
                            self._close_ws(ws)
                            ws = None
                            raise _ObsStartError(
                                "OBS 拒绝了开启虚拟摄像头的请求，请重试"
                            )
                    except _ObsWsError:
                        self._close_ws(ws)
                        ws = None
                        _sleep_brief()
                        continue
                _sleep_brief()

            self._close_ws(ws)
            ws = None
            raise _ObsStartError("OBS 还没准备好，请重试")
        except BaseException:
            self._close_ws(ws)
            raise

    def _start_worker(self, exe: str, holder=None):
        proc = None
        launched = False
        ws = None
        result = None
        try:
            deadline = time.monotonic() + float(_START_TIMEOUT)
            preferred_port, password = self._ws_settings()
            ws_port, overridden = _pick_ws_port(preferred_port)
            cmd = [
                exe,
                "--profile", _PROFILE_NAME,
                "--collection", _PROFILE_NAME,
                "--scene", _SCENE_NAME,
                "--minimize-to-tray",
                "--disable-missing-files-check",
                "--disable-updater",
                "--startvirtualcam",
            ]
            if overridden:
                cmd += ["--websocket_port", str(ws_port)]

            # 再确认一次没有别的 OBS（防止 prepare 期间用户自己打开）
            if _obs_pids():
                raise _ObsStartError(
                    "检测到 OBS 已经在运行。请先把 OBS 完全退出"
                    "（包括右下角托盘图标右键退出），再点开开关。"
                )

            kwargs = {
                "cwd": str(Path(exe).parent),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
            if os.name == "nt" and flags:
                kwargs["creationflags"] = flags
            proc = subprocess.Popen(cmd, **kwargs)
            launched = True
            self._assign_job(proc)
            with self._state_lock:
                self._proc = proc
                self._pid = int(proc.pid)
                self._ws_port = int(ws_port)

            # 等 OBS 控制端口（总预算内）
            port_open = False
            while time.monotonic() < deadline:
                if self._stop_requested.is_set():
                    raise _ObsStartAbort()
                if proc.poll() is not None:
                    raise _ObsStartError(
                        "OBS 启动后进程退出了（请确认 OBS 能正常打开后重试）"
                    )
                if _tcp_open("127.0.0.1", ws_port, timeout=0.5):
                    port_open = True
                    break
                time.sleep(0.25)
            if not port_open:
                raise _ObsStartError(
                    f"OBS 启动超时（{int(round(_START_TIMEOUT))} 秒）——"
                    "请确认 OBS 能正常打开后重试"
                )

            # 连上后轮询就绪（207/NotReady/连接重置当可重试，不杀 OBS）
            ws = self._wait_vcam_ready(ws_port, password, deadline)
            if self._stop_requested.is_set():
                raise _ObsStartAbort()

            # M9 验证（尽力而为，最多打印一行警告）
            try:
                sc = ws.request("GetSceneCollectionList", timeout=3.0)
                cur_name = str(sc.get("currentSceneCollectionName") or "")
                if cur_name and cur_name != _PROFILE_NAME:
                    print(f"{_ts()} [VirtualIO] OBS 场景集合不是 "
                          f"{_PROFILE_NAME}（当前：{cur_name}）")
            except Exception:
                pass
            try:
                inp = ws.request("GetInputList", timeout=3.0)
                names = [
                    str((x or {}).get("inputName") or "")
                    for x in (inp.get("inputs") or [])
                ]
                if names and _SOURCE_NAME not in names:
                    print(f"{_ts()} [VirtualIO] OBS 输入源里没找到 {_SOURCE_NAME}")
            except Exception:
                pass

            with self._state_lock:
                if self._stop_requested.is_set():
                    raise _ObsStartAbort()
                self._vcam_active = True
                self._error = ""
            result = {"ok": True}
        except _ObsStartAbort:
            self._try_stop_virtual_cam(ws)
            self._close_ws(ws)
            ws = None
            self._cleanup_failed_start(proc if launched else None, user_restore=True)
            with self._state_lock:
                self._error = "启动已取消"
            result = {"ok": False, "error": "启动已取消"}
        except _ObsStartError as e:
            self._try_stop_virtual_cam(ws)
            self._close_ws(ws)
            ws = None
            self._cleanup_failed_start(
                proc if launched else None,
                user_restore=(proc is not None or not _obs_pids()),
            )
            msg = str(e) or "OBS 启动失败，请重试"
            with self._state_lock:
                self._error = msg
            result = {"ok": False, "error": msg}
        except Exception as e:
            self._try_stop_virtual_cam(ws)
            self._close_ws(ws)
            ws = None
            self._cleanup_failed_start(
                proc if launched else None,
                user_restore=(proc is not None or not _obs_pids()),
            )
            msg = _human_obs_error(e)
            with self._state_lock:
                self._error = msg
            result = {"ok": False, "error": msg}
        finally:
            self._close_ws(ws)
            with self._state_lock:
                self._starting = False
                final = result if isinstance(result, dict) else {
                    "ok": False,
                    "error": "OBS 启动失败，请重试",
                }
            if isinstance(holder, dict):
                holder["result"] = final
                try:
                    holder["done"].set()
                except Exception:
                    pass

    def _cleanup_failed_start(self, proc, user_restore: bool = True):
        pid = None
        if proc is not None:
            with self._state_lock:
                if self._proc is proc:
                    pid = self._pid
            if not pid:
                try:
                    pid = int(getattr(proc, "pid", 0) or 0)
                except Exception:
                    pid = None
            # 硬结束 OBS（terminate → wait(3) → taskkill /F /PID 兜底），不用 WM_CLOSE
            try:
                self._hard_stop_obs(pid, proc)
            except Exception:
                pass
        # 最后关闭 Job 句柄兜底（已退出只是关句柄；仍活着时由系统结束）
        self._close_job()
        if proc is not None:
            try:
                _wait_proc_exit(proc, pid, 1.5)
            except Exception:
                pass
        with self._state_lock:
            if proc is None or self._proc is proc:
                self._proc = None
                self._pid = None
            self._vcam_active = False
        try:
            # proc 非 None 说明是我们启动的 OBS（刚被硬结束）：强制清哨兵
            self._clean_sentinel_if_stale(force=(proc is not None))
        except Exception:
            pass
        with self._state_lock:
            need = self._prepared
        if need and user_restore:
            try:
                self.restore_after_stop()
            except Exception:
                pass
            with self._state_lock:
                self._prepared = False
        elif need:
            with self._cfg_lock:
                try:
                    self._set_server_enabled(False)
                except Exception:
                    pass
            with self._state_lock:
                self._prepared = False

    # ------------------------------------------------------------------
    # 停止
    # ------------------------------------------------------------------
    def stop(self) -> dict:
        self._stop_requested.set()
        with self._state_lock:
            t = self._start_thread
            self._start_thread = None
        if (t is not None and t.is_alive()
                and t is not threading.current_thread()):
            t.join(timeout=15.0)

        with self._state_lock:
            pid = self._pid
            proc = self._proc
            active = self._vcam_active
            prepared = self._prepared
            ws_port = self._ws_port

        had_own_proc = _proc_alive(proc, pid)
        exited = True
        if had_own_proc:
            # 1) 先尽力优雅停虚拟摄像头（失败也继续；短超时保证 stop 不拖长）
            try:
                cfg_port, pwd = self._ws_settings()
                port = int(ws_port or cfg_port or 4455)
                client = _ObsWsClient("127.0.0.1", port, pwd)
                try:
                    client.connect(open_timeout=1.2)
                    client.request("StopVirtualCam", timeout=1.2)
                finally:
                    client.close()
            except Exception:
                pass
            # 2) 短暂停（0.5–1s）→ 硬结束 OBS（TerminateProcess，不用 WM_CLOSE）
            time.sleep(_STOP_PAUSE)
            try:
                exited = self._hard_stop_obs(pid, proc)
            except Exception:
                exited = not _proc_alive(proc, pid)
            if not exited:
                # 最后关 Job 句柄（KILL_ON_JOB_CLOSE）兜底
                self._close_job()
                exited = _wait_proc_exit(proc, pid, 1.0)
            else:
                self._close_job()
        else:
            self._close_job()

        if not exited:
            msg = "OBS 没能正常关闭，请稍后在任务管理器里结束 obs64.exe 再重试"
            with self._state_lock:
                self._error = msg
                self._starting = False
            return {"ok": False, "error": msg}

        with self._state_lock:
            self._pid = None
            self._proc = None
            self._vcam_active = False
            self._starting = False
            self._ws_port = 0
            self._error = ""
        # 硬结束 OBS 可能被 OBS 当作异常退出：停后清掉 .sentinel，避免下次弹恢复框
        try:
            self._clean_sentinel_if_stale(force=had_own_proc)
        except Exception:
            pass
        if prepared or active:
            try:
                self.restore_after_stop()
            except Exception as e:
                print(f"{_ts()} [VirtualIO] 还原 OBS 配置失败（忽略）: "
                      f"{type(e).__name__}")
            with self._state_lock:
                self._prepared = False
        return {"ok": True}

    # ------------------------------------------------------------------
    # Job Object（M10）
    # ------------------------------------------------------------------
    def _assign_job(self, proc):
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation",
                     JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            kernel32.CreateJobObjectW.argtypes = [
                ctypes.c_void_p, wintypes.LPCWSTR
            ]
            kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
            ]
            kernel32.SetInformationJobObject.restype = wintypes.BOOL
            kernel32.AssignProcessToJobObject.argtypes = [
                wintypes.HANDLE, wintypes.HANDLE
            ]
            kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x2000
            ok = kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)
            )
            if not ok:
                kernel32.CloseHandle(job)
                return
            hproc = int(getattr(proc, "_handle"))
            ok = kernel32.AssignProcessToJobObject(
                job, wintypes.HANDLE(hproc)
            )
            if not ok:
                kernel32.CloseHandle(job)
                return
            with self._state_lock:
                old = self._job_handle
                self._job_handle = job
            if old:
                try:
                    kernel32.CloseHandle(wintypes.HANDLE(int(old)))
                except Exception:
                    pass
        except Exception as e:
            print(f"{_ts()} [VirtualIO] 绑定 OBS 到 Job Object 失败（忽略）: "
                  f"{type(e).__name__}")

    def _close_job(self):
        with self._state_lock:
            h = self._job_handle
            self._job_handle = None
        if not h or os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(wintypes.HANDLE(int(h)))
        except Exception:
            pass