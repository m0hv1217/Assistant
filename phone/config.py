# -*- coding: utf-8 -*-
"""手机网关配置读取。

对外只认 config/phone.json；文件缺失或写坏时一律退回代码默认值，
而且默认 enabled=False——「没配置」不等于「自己开起来」。

stranger 段（2026-12-18，陌生人主动播报）：
- 默认 mode="off"（整项关）：不调 Controller、不写审计、不写任何文件；
- 非法值一律回默认，不抛异常（POST /stranger 的严格校验在 validate_stranger_update）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "phone.json"
DEFAULT_CONFIG_PATH = CONFIG_PATH

STRANGER_MODES = ("off", "notify", "speak")
# POST /stranger 只允许补丁这 7 个键；controller_url 等服务器配置不可由面板改。
STRANGER_UPDATE_KEYS = ("mode", "cooldown_sec", "quiet_enabled", "quiet_start",
                        "quiet_end", "stranger_voice", "place")
STRANGER_DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "cooldown_sec": 60,
    "quiet_enabled": True,
    "quiet_start": "23:00",
    "quiet_end": "07:00",
    "stranger_voice": False,
    "place": "客厅",
    "controller_url": "http://127.0.0.1:8095",
}
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


@dataclass
class PhoneLinkConfig:
    host: str = ""
    port: int = 8899
    code: str = ""
    token: str = ""


@dataclass
class PhoneConfig:
    enabled: bool = False
    listen: str = "127.0.0.1"
    port: int = 8099
    push_port: int = 8930
    phone: PhoneLinkConfig = field(default_factory=PhoneLinkConfig)
    poll_ai_sec: float = 2.0
    poll_recent_sec: float = 5.0
    discover: bool = True
    vision: dict[str, Any] = field(default_factory=lambda: {"enabled": True, "prefer_phone": True})
    context: dict[str, Any] = field(default_factory=lambda: {"window_hours": 12, "max_items": 6})
    stranger: dict[str, Any] = field(default_factory=lambda: dict(STRANGER_DEFAULTS))
    source_path: str = ""

    def context_int(self, key: str, default: int) -> int:
        try:
            return int((self.context or {}).get(key, default))
        except Exception:
            return default

    def context_float(self, key: str, default: float) -> float:
        try:
            return float((self.context or {}).get(key, default))
        except Exception:
            return default

    def auth_ready(self) -> bool:
        return bool((self.phone.code or "").strip() or (self.phone.token or "").strip())

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "listen": self.listen,
            "port": int(self.port),
            "push_port": int(self.push_port),
            "phone": {
                "host": self.phone.host,
                "port": int(self.phone.port),
                "has_code": bool((self.phone.code or "").strip()),
                "has_token": bool((self.phone.token or "").strip()),
            },
            "poll_ai_sec": float(self.poll_ai_sec),
            "poll_recent_sec": float(self.poll_recent_sec),
            "discover": bool(self.discover),
            "vision": dict(self.vision or {}),
            "context": dict(self.context or {}),
            "stranger": dict(self.stranger or {}),
        }


DEFAULTS = {
    "enabled": False,
    "listen": "127.0.0.1",
    "port": 8099,
    "push_port": 8930,
    "phone": {"host": "", "port": 8899, "code": "", "token": ""},
    "poll_ai_sec": 2.0,
    "poll_recent_sec": 5.0,
    "discover": True,
    "vision": {"enabled": True, "prefer_phone": True},
    "context": {"window_hours": 12, "max_items": 6},
    "stranger": dict(STRANGER_DEFAULTS),
}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("1", "true", "yes", "on", "是", "开"):
            return True
        if s in ("0", "false", "no", "off", "否", "关"):
            return False
    return default


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except Exception:
        return default
    return max(lo, min(hi, n))


def _as_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        x = float(value)
    except Exception:
        return default
    if x != x:
        return default
    return max(lo, min(hi, x))


def parse_hhmm(value: Any) -> tuple[int, int] | None:
    """解析 HH:MM（允许 1–2 位小时）；非法返回 None。"""
    if not isinstance(value, str):
        return None
    m = _HHMM_RE.match(value.strip())
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _fmt_hhmm(pair: tuple[int, int] | None, default: str) -> str:
    if pair is None:
        return default
    return f"{pair[0]:02d}:{pair[1]:02d}"


def _as_url(value: Any, default: str) -> str:
    s = str(value or "").strip()
    if not s:
        return default
    low = s.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return default
    return s.rstrip("/") or default


def normalize_stranger(raw: Any) -> dict[str, Any]:
    """把 stranger 段整理成固定形状；非法值回默认（读取时不抛异常）。"""
    src = raw if isinstance(raw, dict) else {}
    mode_raw = str(src.get("mode", "off") or "").strip().lower()
    mode = mode_raw if mode_raw in STRANGER_MODES else "off"
    cooldown = _as_float(src.get("cooldown_sec", 60), 60.0, 0.0, 3600.0)
    if float(cooldown).is_integer():
        cooldown = int(cooldown)
    quiet_start = _fmt_hhmm(parse_hhmm(src.get("quiet_start", "23:00")), "23:00")
    quiet_end = _fmt_hhmm(parse_hhmm(src.get("quiet_end", "07:00")), "07:00")
    place = str(src.get("place", "客厅") or "").strip() or "客厅"
    controller_url = _as_url(src.get("controller_url", "http://127.0.0.1:8095"),
                             "http://127.0.0.1:8095")
    return {
        "mode": mode,
        "cooldown_sec": cooldown,
        "quiet_enabled": _as_bool(src.get("quiet_enabled", True), True),
        "quiet_start": quiet_start,
        "quiet_end": quiet_end,
        "stranger_voice": _as_bool(src.get("stranger_voice", False), False),
        "place": place,
        "controller_url": controller_url,
    }


def validate_stranger_update(patch: Any, current: dict[str, Any] | None) -> dict[str, Any]:
    """严格校验 POST /stranger 的补丁；不合法抛 ValueError（中文原因）。"""
    if not isinstance(patch, dict):
        raise ValueError("请求体必须是 JSON 对象")
    unknown = [str(k) for k in patch.keys() if k not in STRANGER_UPDATE_KEYS]
    if unknown:
        raise ValueError("不支持的字段：" + "、".join(unknown))
    if "mode" not in patch:
        raise ValueError("缺少 mode（只能是 off / notify / speak）")
    mode_raw = patch.get("mode")
    if not isinstance(mode_raw, str) or mode_raw.strip().lower() not in STRANGER_MODES:
        raise ValueError("mode 只能是 off / notify / speak")
    out = normalize_stranger(current)
    out["mode"] = mode_raw.strip().lower()
    if "cooldown_sec" in patch:
        v = patch.get("cooldown_sec")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("cooldown_sec 必须是 0–3600 之间的数字")
        fv = float(v)
        if fv != fv or fv < 0 or fv > 3600:
            raise ValueError("cooldown_sec 必须在 0–3600 秒之间")
        out["cooldown_sec"] = int(fv) if fv.is_integer() else fv
    if "quiet_enabled" in patch:
        v = patch.get("quiet_enabled")
        if not isinstance(v, bool):
            raise ValueError("quiet_enabled 必须是 true 或 false")
        out["quiet_enabled"] = v
    for key in ("quiet_start", "quiet_end"):
        if key in patch:
            pair = parse_hhmm(patch.get(key))
            if pair is None:
                raise ValueError(f"{key} 必须是 HH:MM（例如 23:00）")
            out[key] = f"{pair[0]:02d}:{pair[1]:02d}"
    if "stranger_voice" in patch:
        v = patch.get("stranger_voice")
        if not isinstance(v, bool):
            raise ValueError("stranger_voice 必须是 true 或 false")
        out["stranger_voice"] = v
    if "place" in patch:
        v = patch.get("place")
        if not isinstance(v, str) or not v.strip():
            raise ValueError("place 不能为空")
        v = v.strip()
        if len(v) > 40:
            raise ValueError("place 最多 40 个字符")
        out["place"] = v
    return out


def config_from_dict(raw: dict[str, Any] | None, *, source_path: str = "") -> PhoneConfig:
    raw = raw if isinstance(raw, dict) else {}
    phone_raw = raw.get("phone") if isinstance(raw.get("phone"), dict) else {}
    vision_raw = raw.get("vision") if isinstance(raw.get("vision"), dict) else {}
    context_raw = raw.get("context") if isinstance(raw.get("context"), dict) else {}
    cfg = PhoneConfig()
    cfg.enabled = _as_bool(raw.get("enabled", False), False)
    cfg.listen = str(raw.get("listen") or "127.0.0.1").strip() or "127.0.0.1"
    cfg.port = _as_int(raw.get("port", 8099), 8099, 1, 65535)
    cfg.push_port = _as_int(raw.get("push_port", 8930), 8930, 1, 65535)
    cfg.phone = PhoneLinkConfig(
        host=str(phone_raw.get("host") or "").strip(),
        port=_as_int(phone_raw.get("port", 8899), 8899, 1, 65535),
        code=str(phone_raw.get("code") or "").strip(),
        token=str(phone_raw.get("token") or "").strip(),
    )
    cfg.poll_ai_sec = _as_float(raw.get("poll_ai_sec", 2.0), 2.0, 0.1, 3600.0)
    cfg.poll_recent_sec = _as_float(raw.get("poll_recent_sec", 5.0), 5.0, 0.1, 3600.0)
    cfg.discover = _as_bool(raw.get("discover", True), True)
    cfg.vision = {
        "enabled": _as_bool(vision_raw.get("enabled", True), True),
        "prefer_phone": _as_bool(vision_raw.get("prefer_phone", True), True),
    }
    cfg.context = {
        "window_hours": _as_float(context_raw.get("window_hours", 12), 12.0, 0.1, 24.0 * 30),
        "max_items": _as_int(context_raw.get("max_items", 6), 6, 1, 50),
    }
    cfg.stranger = normalize_stranger(raw.get("stranger"))
    cfg.source_path = source_path
    return cfg


def load_config(path: str | Path | None = None) -> PhoneConfig:
    target = Path(path) if path else CONFIG_PATH
    if not target.is_file():
        return config_from_dict({}, source_path=str(target))
    try:
        raw = json.loads(target.read_bytes().decode("utf-8-sig"))
    except Exception as exc:
        print(f"[手机网关] 配置文件读不了（{target}）：{type(exc).__name__}: {exc}，先用默认值")
        return config_from_dict({}, source_path=str(target))
    return config_from_dict(raw, source_path=str(target))


def project_root() -> Path:
    return ROOT
