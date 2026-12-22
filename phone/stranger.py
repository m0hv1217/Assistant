# -*- coding: utf-8 -*-
"""陌生人主动播报（伴随功能 ③，默认整项关）。

职责：
- 只看「新入库且非重复」的识别条目（accepted and not duplicate）；
- 判定：faceCount>0 且未认出名字（faceName 缺失/为空 → face_name_missing；
  faceName=="不认识的人" → face_name_unknown）；stranger_voice=true 时
  speakerName=="不认识的人" 也算（voice_unknown）；
- 防骚扰：安静时段（本机本地时间，含起点不含终点，start==end 视为不静音）、
  全局冷却（同一次「真的发出过动作尝试」后 cooldown_sec 秒内不再动作）、
  播报中 Controller 回 409 busy → skipped_busy（不排队不叠音）；
- 动作：mode=speak POST {controller_url}/api/speak；mode=notify POST
  {controller_url}/api/notice；只用标准库 urllib.request（timeout 1.5s）；
- 审计：data/phone/stranger_alerts.jsonl（一行一条 JSON）；data/phone 不可写时
  由 PhoneGateway 的 data_dir 回退机制兜底到 phone_data/；
- mode=off 时什么都不做：不发请求、不写审计、不记 recent、不建文件。

已知取舍（与文档一致）：
- 「同一陌生人 60 秒一次」在本批实现为全局冷却（上限，不是周期提醒）——
  以事件为驱动，人一直站着但手机不再产生新确认结论时只会提醒一次；
- handed_to_tts 只表示已交给语音引擎，真正出声可能因冷启动延后。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import ROOT, normalize_stranger, parse_hhmm

DEFAULT_TEMPLATE_PATH = ROOT / "config" / "prompts" / "stranger.md"
FALLBACK_TEMPLATE = "提醒：{place}有一位我不认识的人。"
AUDIT_FILENAME = "stranger_alerts.jsonl"
RECENT_MAX = 20
POST_TIMEOUT = 1.5
UNKNOWN_NAME = "不认识的人"


def _trigger_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "seq": item.get("seq"),
        "kind": item.get("kind"),
        "faceCount": item.get("faceCount"),
        "faceName": item.get("faceName"),
        "speakerName": item.get("speakerName"),
        "personCount": item.get("personCount"),
    }


def _is_positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def evaluate_trigger(item: dict[str, Any], stranger_voice: bool = False) -> tuple[bool, str]:
    """按 AC-D2 判断一条已入库记录要不要触发；返回 (触发?, reason)。"""
    item = item if isinstance(item, dict) else {}
    face_name = item.get("faceName")
    if _is_positive_number(item.get("faceCount")):
        if face_name is None or (isinstance(face_name, str) and not face_name.strip()):
            return True, "face_name_missing"
        if isinstance(face_name, str) and face_name.strip() == UNKNOWN_NAME:
            return True, "face_name_unknown"
    if stranger_voice:
        speaker = item.get("speakerName")
        if isinstance(speaker, str) and speaker.strip() == UNKNOWN_NAME:
            return True, "voice_unknown"
    return False, ""


def in_quiet_window(now_ts: float, quiet_enabled: bool,
                    quiet_start: str, quiet_end: str) -> bool:
    """安静时段判定：本机本地时间；含起点、不含终点；跨零点；start==end 不静音。"""
    if not quiet_enabled:
        return False
    s_pair = parse_hhmm(quiet_start)
    e_pair = parse_hhmm(quiet_end)
    if s_pair is None or e_pair is None:
        return False
    s_min = s_pair[0] * 60 + s_pair[1]
    e_min = e_pair[0] * 60 + e_pair[1]
    if s_min == e_min:
        return False
    lt = time.localtime(now_ts)
    cur = lt.tm_hour * 60 + lt.tm_min
    if s_min < e_min:
        return s_min <= cur < e_min
    return cur >= s_min or cur < e_min


class StrangerAlerter:
    """陌生人提醒判定 + 冷却 + 安静时段 + 模式 + 审计（线程安全）。"""

    def __init__(self, config: dict[str, Any] | None = None, *,
                 data_dir: str | Path,
                 template_path: str | Path | None = None,
                 opener: Callable[..., Any] | None = None):
        self._lock = threading.RLock()
        self._cfg = normalize_stranger(config)
        self.data_dir = Path(data_dir)
        self.audit_path = self.data_dir / AUDIT_FILENAME
        self.template_path = Path(template_path) if template_path else DEFAULT_TEMPLATE_PATH
        self._opener = opener or urllib.request.urlopen
        self._last_action_ts: float | None = None
        self._template_idx = 0
        self._recent: deque[dict[str, Any]] = deque(maxlen=RECENT_MAX)
        self._last_alert: dict[str, Any] | None = None
        self._audit_warned = False

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def update_config(self, config: dict[str, Any] | None) -> None:
        with self._lock:
            self._cfg = normalize_stranger(config)

    def config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._cfg)

    # ------------------------------------------------------------------
    # 文案模板（每次现读，改完下一次生效）
    # ------------------------------------------------------------------
    def _template_lines(self) -> list[str]:
        try:
            raw = self.template_path.read_text(encoding="utf-8-sig")
        except Exception:
            return [FALLBACK_TEMPLATE]
        lines: list[str] = []
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            lines.append(s)
        return lines or [FALLBACK_TEMPLATE]

    def _next_text_locked(self) -> str:
        lines = self._template_lines()
        idx = self._template_idx % len(lines)
        self._template_idx += 1
        place = str(self._cfg.get("place") or "客厅")
        return lines[idx].replace("{place}", place)

    # ------------------------------------------------------------------
    # 审计
    # ------------------------------------------------------------------
    def _append_audit(self, record: dict[str, Any]) -> None:
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.audit_path, "ab") as fh:
                fh.write(line)
        except Exception as exc:
            if not self._audit_warned:
                self._audit_warned = True
                print(f"[陌生人提醒] 写审计失败（{self.audit_path}）：{type(exc).__name__}: {exc}")

    def _record_locked(self, *, now: float, mode: str, result: str, reason: str,
                       text: str, trigger: dict[str, Any], detail: str = "") -> dict[str, Any]:
        rec = {
            "ts": round(float(now), 3),
            "mode": mode,
            "result": result,
            "reason": reason,
            "text": text,
            "trigger": dict(trigger),
            "detail": detail,
        }
        self._recent.append(rec)
        self._last_alert = rec
        self._append_audit(rec)
        return dict(rec)

    # ------------------------------------------------------------------
    # HTTP（锁外调用；timeout=1.5s，不抛异常）
    # ------------------------------------------------------------------
    def _post_json(self, url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            with self._opener(req, timeout=POST_TIMEOUT) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                raw = resp.read(65536)
        except urllib.error.HTTPError as exc:
            status = int(exc.code or 0)
            try:
                raw = exc.read(65536)
            except Exception:
                raw = b""
        except Exception as exc:
            reason = getattr(exc, "reason", None) or exc
            return 0, {}, f"连不上 Controller：{reason}"
        try:
            obj = json.loads(raw.decode("utf-8-sig")) if raw else {}
        except Exception:
            obj = {}
        if not isinstance(obj, dict):
            obj = {}
        return status, obj, ""

    def _perform(self, mode: str, base_url: str, text: str) -> tuple[str, str]:
        base = base_url.rstrip("/")
        if mode == "notify":
            status, obj, err = self._post_json(base + "/api/notice",
                                               {"text": text, "source": "stranger"})
            if err:
                return "failed", err
            if status == 200 and obj.get("ok") is True:
                nid = obj.get("id")
                return "notified", (f"id={nid}" if nid is not None else "")
            return "failed", str(obj.get("error") or f"HTTP {status}")[:180]
        status, obj, err = self._post_json(base + "/api/speak",
                                           {"text": text, "source": "stranger"})
        if err:
            return "failed", err
        if status == 409 and obj.get("busy") is True:
            return "skipped_busy", "语音正在播报"
        if status == 200 and obj.get("ok") is True:
            n = obj.get("sentences")
            return "handed_to_tts", (f"sentences={n}" if n is not None else "")
        return "failed", str(obj.get("error") or f"HTTP {status}")[:180]

    # ------------------------------------------------------------------
    # 对外：处理一批 IngestResult（accepted and not duplicate 才看）
    # ------------------------------------------------------------------
    def on_items(self, results: Iterable[Any],
                 now_fn: Callable[[], float] = time.time) -> list[dict[str, Any]]:
        triggers: list[tuple[dict[str, Any], str]] = []
        with self._lock:
            voice_on = bool(self._cfg.get("stranger_voice", False))
        for r in results or []:
            if r is None:
                continue
            accepted = bool(getattr(r, "accepted", False))
            duplicate = bool(getattr(r, "duplicate", True))
            if not (accepted and not duplicate):
                continue
            item = getattr(r, "item", None)
            if not isinstance(item, dict):
                continue
            fired, reason = evaluate_trigger(item, stranger_voice=voice_on)
            if fired:
                triggers.append((item, reason))
        if not triggers:
            return []
        out: list[dict[str, Any]] = []
        for item, reason in triggers:
            rec = self._handle_one(item, reason, now_fn)
            if rec is not None:
                out.append(rec)
        return out

    def _handle_one(self, item: dict[str, Any], reason: str,
                    now_fn: Callable[[], float]) -> dict[str, Any] | None:
        trigger = _trigger_summary(item)
        with self._lock:
            cfg = dict(self._cfg)
            mode = str(cfg.get("mode") or "off")
            if mode not in ("notify", "speak"):
                return None
            now = float(now_fn())
            if in_quiet_window(now, bool(cfg.get("quiet_enabled", True)),
                               str(cfg.get("quiet_start") or "23:00"),
                               str(cfg.get("quiet_end") or "07:00")):
                return self._record_locked(
                    now=now, mode=mode, result="skipped_quiet", reason=reason,
                    text="", trigger=trigger, detail="安静时段",
                )
            cooldown = float(cfg.get("cooldown_sec", 60) or 0)
            last = self._last_action_ts
            if cooldown > 0 and last is not None and (now - last) < cooldown:
                left = max(0.0, cooldown - (now - last))
                return self._record_locked(
                    now=now, mode=mode, result="skipped_cooldown", reason=reason,
                    text="", trigger=trigger, detail=f"冷却中（还剩 {left:.1f} 秒）",
                )
            text = self._next_text_locked()
            base_url = str(cfg.get("controller_url") or "http://127.0.0.1:8095")
            transport = {"mode": mode, "base_url": base_url, "text": text, "now": now}

        # 锁外发 HTTP；慢请求不卡网关 /state
        result, detail = self._perform(transport["mode"], transport["base_url"], transport["text"])

        with self._lock:
            rec = self._record_locked(
                now=transport["now"], mode=transport["mode"], result=result,
                reason=reason, text=transport["text"], trigger=trigger, detail=detail,
            )
            if result in ("handed_to_tts", "notified", "failed"):
                self._last_action_ts = transport["now"]
            return rec

    # ------------------------------------------------------------------
    # 状态（/state 的 stranger 字段）
    # ------------------------------------------------------------------
    def state(self, now_fn: Callable[[], float] = time.time) -> dict[str, Any]:
        with self._lock:
            cfg = dict(self._cfg)
            last = dict(self._last_alert) if self._last_alert else None
            recent = [dict(x) for x in self._recent]
        now = float(now_fn())
        q_enabled = bool(cfg.get("quiet_enabled", True))
        q_start = str(cfg.get("quiet_start") or "23:00")
        q_end = str(cfg.get("quiet_end") or "07:00")
        return {
            "mode": cfg.get("mode", "off"),
            "cooldown": cfg.get("cooldown_sec", 60),
            "cooldown_sec": cfg.get("cooldown_sec", 60),
            "quiet": {
                "enabled": q_enabled,
                "start": q_start,
                "end": q_end,
                "now": in_quiet_window(now, q_enabled, q_start, q_end),
            },
            "quiet_enabled": q_enabled,
            "quiet_start": q_start,
            "quiet_end": q_end,
            "stranger_voice": bool(cfg.get("stranger_voice", False)),
            "place": cfg.get("place", "客厅"),
            "controller_url": cfg.get("controller_url", ""),
            "last_alert": last,
            "recent_alerts": recent,
        }
