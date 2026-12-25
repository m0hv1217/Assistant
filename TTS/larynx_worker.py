#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""rustlarynx（纯 DSP 合成引擎，实验档）的 TTS 进程。

引擎位置：<RUSTLARYNX>（Rust 版 IPA 合成器：谐波声源 + FIR 频谱包络 + ADSR，
没有任何神经网络权重，所以**没有"加载模型"这一步**）。

协议与 TTS/tts_worker.py、gsv_worker.py、api_worker.py 完全一致，Controller 一行不用改：
    启动：{"event": "ready", "engine": "larynx", "voice": ..., "exe": ..., "load_sec": ...}
    请求：{"id": 1, "text": "你好", "out": "...a.wav", "voice": "female_base"}
    应答：{"id": 1, "ok": true, "audio_path": ..., "sample_rate": 44100,
           "dur": ..., "elapsed": ..., "rtf": ..., "voice": ..., "peak": ...}
    只有 "@@TTS@@ " 开头的行是协议行，其它输出走 stderr。

实测（2026-12-04，i7-10750H）：进程启动 0.02 秒，一句 20 字 0.23–0.35 秒出 2–4 秒音频
（RTF≈0.10），44.1 kHz / 16 bit / 单声道，峰值 0.8–0.99。**比 MOSS 快 15–40 倍，
不占显存、只吃一个核的一部分。**

⚠ 实验档的边界（不要指望它像神经 TTS）：
    · 它是共振峰合成，可懂度有限 —— 同一批句子用 whisper-small 反听，CER 约 50%
      （MOSS 约 0%，GSV 约 1%）。能听出"在说话"、语气也对，但**内容容易听错**。
    · 所以界面上标「实验」，默认引擎不动它；要用请自己在下拉里选。

文字处理（很重要，不做会被念成字母）：rustlarynx 的 G2P 只认汉字/拼音/IPA，
    数字与英文单词会被**逐个字母**念出来或直接跳过（实测「3点20分」→「t j ɛ n f ə n t u4」、
    「WiFi」→「i i」）。所以这里先把阿拉伯数字转中文读法、把西文缩写按字母名念，
    再做一遍朗读清洗（去 markdown / 网址 / emoji）。

手工调试：
    <snn_env python> TTS/larynx_worker.py --tts-root <RUSTLARYNX> --voice female_base
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

MARK = "@@TTS@@ "
for _s in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
_proto = sys.stdout

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = r"<RUSTLARYNX>"
DEFAULT_VOICE = "female_base"
MAX_TEXT = 400                 # 单句上限（Controller 已按 40 字切过，这里只兜底）
SAY_TIMEOUT_SEC = 60.0

# 静态声线兜底（读不到 config / 引擎 presets 时仍可用；N1-C2d-1 起
# worker 认可的音色由 accepted_voices() 动态合并 config + 引擎 presets）
KNOWN_VOICES = (
    "female_base", "female_soft", "male_base", "male_warm", "male_elder", "child",
    "ref_o_v4", "teto_v3", "teto_v4", "teto_v5",
)


def emit(obj: dict) -> None:
    _proto.write(MARK + json.dumps(obj, ensure_ascii=False) + "\n")
    _proto.flush()


# 控制台安全：Controller/启动器的控制台在中文 Windows 上是 GBK，一旦把 IPA 字符
# （larynx 的报错里会带 `niː` 这种）原样 print 出去，父进程会抛 UnicodeEncodeError，
# 表现成"试听直接报错"。所以协议与日志里的文本都过滤成 GBK 编得出来的字符。
_SAFE_EXTRA = set("，。、；：？！…—·【】（）《》〈〉“”‘’　")


def _safe(s: object) -> str:
    out = []
    for ch in str(s):
        o = ord(ch)
        if 0x20 <= o <= 0x7E or 0x4E00 <= o <= 0x9FFF or ch in _SAFE_EXTRA:
            out.append(ch)
        elif ch in "\n\t":
            out.append(" ")
    return "".join(out)


def log(msg: str) -> None:
    print(f"[larynx-tts] {_safe(msg)}", file=sys.stderr, flush=True)


def _registry_path() -> Path:
    """与 gsv_worker._registry_path() 同口径：<项目根>/config/tts_voices.json。"""
    return ROOT / "config" / "tts_voices.json"


def config_larynx_voices() -> list[str]:
    """现读 config/tts_voices.json：engine=larynx 且 ready 的音色 key。"""
    try:
        reg = json.loads(_registry_path().read_text(encoding="utf-8"))
    except Exception as e:
        log(f"读音色清单失败（用静态兜底）：{type(e).__name__}: {e}")
        return []
    out: list[str] = []
    for key, item in (reg.get("voices") or {}).items():
        if not isinstance(item, dict):
            continue
        if str(item.get("engine") or "").strip().lower() != "larynx":
            continue
        if item.get("ready"):
            out.append(str(key))
    return out


def parse_presets_output(text: str) -> list[str]:
    """解析 `larynx presets`：「声线：」到「情绪：」之间每行的第一个词是声线 id。"""
    out: list[str] = []
    in_voice = False
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        low = s.lower()
        if not in_voice and (s.startswith("声线") or low.startswith("voices")):
            in_voice = True
            continue
        if in_voice and (s.startswith("情绪") or low.startswith("moods")
                         or low.startswith("emotions")):
            break
        if in_voice:
            parts = s.replace("\t", " ").split()
            if parts:
                out.append(parts[0])
    return out


def engine_preset_voices(exe: Path, root: Path) -> list[str]:
    """问引擎自己支持哪些声线（`larynx.exe presets`）；失败返回空，不拦启动。"""
    try:
        r = subprocess.run([str(exe), "presets"], capture_output=True,
                           timeout=15, cwd=str(root))
        txt = ((r.stdout or b"") + b"\n" + (r.stderr or b"")).decode("utf-8", "replace")
        return parse_presets_output(txt)
    except Exception as e:
        log(f"读引擎声线清单失败（用配置+静态兜底）：{type(e).__name__}: {e}")
        return []


def accepted_voices(exe: Path | None = None, root: Path | None = None) -> list[str]:
    """worker 认可的音色 = 静态 KNOWN_VOICES ∪ config larynx ready ∪ 引擎 presets。

    N1-C2d-1：原来只认写死的 10 个，绑 v_984972cd / v_3acf9e20 等 config 里
    ready 的 larynx 声线会被静默换成启动音色；现在动态对齐配置与引擎。
    """
    out = list(KNOWN_VOICES)
    seen = set(out)
    for v in config_larynx_voices():
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    if exe is not None:
        for v in engine_preset_voices(Path(exe), Path(root or DEFAULT_ROOT)):
            if v and v not in seen:
                seen.add(v)
                out.append(v)
    return out


# ---------------------------------------------------------------- 引擎位置
def resolve_exe(root: Path, explicit: str = "") -> Path | None:
    """按"显式给的 → 环境变量 → 几个常见位置"找 larynx.exe。"""
    cands: list[Path] = []
    if explicit:
        cands.append(Path(explicit))
    env = os.environ.get("LARYNX_EXE", "").strip()
    if env:
        cands.append(Path(env))
    cands += [root / "target" / "release" / "larynx.exe",
              root / "target" / "debug" / "larynx.exe",
              root / "larynx.exe"]
    for c in cands:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


# ---------------------------------------------------------------- 文字规整
_DIGIT_CN = "零一二三四五六七八九"
_UNIT_CN = ("", "十", "百", "千")


def _zh_below_10000(n: int) -> str:
    s, zero = "", False
    for i, unit in ((3, "千"), (2, "百"), (1, "十"), (0, "")):
        d = (n // (10 ** i)) % 10
        if d:
            if zero:
                s += "零"
                zero = False
            s += _DIGIT_CN[d] + unit
        elif s:
            zero = True
    if s.startswith("一十"):
        s = s[1:]
    return s


def zh_number(n: int) -> str:
    if n < 0:
        return "负" + zh_number(-n)
    if n == 0:
        return "零"
    if n < 10000:
        return _zh_below_10000(n)
    for unit, div in (("亿", 100000000), ("万", 10000)):
        if n >= div:
            head, tail = divmod(n, div)
            s = zh_number(head) + unit
            if tail:
                s += ("零" if tail < div // 10 else "") + zh_number(tail)
            return s
    return str(n)


def _digits_cn(s: str) -> str:
    return "".join(_DIGIT_CN[int(c)] for c in s)


# 西文字母名（按中文习惯念，避免被 G2P 逐个当 IPA 跳过）
_LETTER_CN = {
    "a": "诶", "b": "必", "c": "西", "d": "迪", "e": "伊", "f": "艾弗", "g": "吉",
    "h": "艾尺", "i": "爱", "j": "杰", "k": "开", "l": "艾勒", "m": "艾姆",
    "n": "恩", "o": "欧", "p": "匹", "q": "丘", "r": "阿尔", "s": "艾斯",
    "t": "提", "u": "优", "v": "维", "w": "达不溜", "x": "艾克斯", "y": "歪", "z": "贼",
}

_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF"
    "\U00002190-\U000021FF\U0000FE0F\U00002B00-\U00002BFF]+")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)
_MD_RE = re.compile(r"[*_`#>~|\[\]{}]|(?<!\d)\^|\\(?=[^\s])")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_LATIN_RE = re.compile(r"[A-Za-z]{1,}")
_CJK_RE = re.compile(r"[\u3400-\u9FFF]")


def clean_text(text: str) -> str:
    """朗读清洗：去 markdown / 网址 / emoji，压空白。"""
    s = _URL_RE.sub("", text or "")
    s = _EMOJI_RE.sub("", s)
    s = _MD_RE.sub("", s)
    s = s.replace("——", "，").replace("…", "，").replace("・", "，")
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"\s*,\s*", "，", s)
    return s.strip()


def normalize_for_g2p(text: str) -> tuple[str, bool]:
    """把数字/西文换成 larynx 读得出来的中文。返回 (规整后的文本, 是否含中文)。"""
    has_cjk = bool(_CJK_RE.search(text))
    if not has_cjk:
        return text, False          # 纯外文：调用方改成 --mode english

    def num_sub(m: re.Match) -> str:
        raw = m.group(0)
        start, end = m.start(), m.end()
        tail = text[end:end + 2]
        try:
            if "." in raw:
                a, b = raw.split(".", 1)
                return zh_number(int(a)) + "点" + _digits_cn(b)
            n = int(raw)
        except ValueError:
            return raw
        # 四位数字后面跟「年」按位念（2026 年 → 二零二六年）
        if len(raw) == 4 and tail.startswith("年"):
            return _digits_cn(raw)
        return zh_number(n)

    out = _NUM_RE.sub(num_sub, text)
    out = out.replace("%", "百分之")

    def lat_sub(m: re.Match) -> str:
        return "".join(_LETTER_CN.get(ch.lower(), "") for ch in m.group(0))

    out = _LATIN_RE.sub(lat_sub, out)
    return out, True


def variant_for_g2p(text: str, voice: str, nat2: bool, sr: int,
                    mood: str, dict_path: Path | None,
                    eng_dic: Path | None, lts: Path | None) -> list[str]:
    """拼一条 say 命令（不含 exe）。"""
    say_text, has_cjk = normalize_for_g2p(text)
    cmd = ["say", "-t", say_text,
           "-o", "@OUT@",
           "--voice", voice,
           "--sr", str(sr)]
    if nat2:
        cmd.append("--nat2")
    if mood and mood != "neutral":
        cmd += ["--mood", mood]
    if not has_cjk:
        cmd += ["--mode", "english"]
        if eng_dic and eng_dic.is_file():
            cmd += ["--english-dict", str(eng_dic)]
        if lts and lts.is_file():
            cmd += ["--dict", str(lts)]
    elif dict_path and dict_path.is_file():
        cmd += ["--dict", str(dict_path)]
    return cmd


# ---------------------------------------------------------------- 合成
def wav_stats(path: Path) -> tuple[float, int, float]:
    """(时长, 采样率, 峰值)；只认 16 bit PCM。"""
    with wave.open(str(path), "rb") as w:
        n, sr, ch, sw = w.getnframes(), w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(n)
    if sw != 2:
        return (n / sr if sr else 0.0), sr, 0.0
    peak = 0.0
    if raw:
        cnt = len(raw) // 2
        for v in struct.unpack("<%dh" % cnt, raw[:cnt * 2]):
            a = abs(v)
            if a > peak:
                peak = a
        peak /= 32768.0
    return (n / sr if sr else 0.0), sr, peak


def synthesize(exe: Path, cwd: Path, text: str, out: Path, voice: str, *,
               nat2: bool, sr: int, mood: str,
               dict_path: Path | None, eng_dic: Path | None,
               lts: Path | None) -> dict:
    t0 = time.time()
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        try:
            out.unlink()
        except OSError:
            pass

    cmd = [str(exe)] + [str(x) for x in variant_for_g2p(
        text, voice, nat2, sr, mood, dict_path, eng_dic, lts)]
    cmd = [c if c != "@OUT@" else str(out) for c in cmd]
    log("执行：" + " ".join(cmd[1:5]) + f" … -o {out.name}")

    try:
        r = subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                           timeout=SAY_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        raise ValueError(f"合成超过 {SAY_TIMEOUT_SEC:.0f} 秒没出结果")

    err = (r.stderr or b"").decode("utf-8", "replace").strip()
    if r.returncode != 0 or not out.is_file():
        tail = err.splitlines()[-3:] if err else []
        raise ValueError("引擎没出音频（退出码 %d）%s"
                         % (r.returncode, ("：" + " / ".join(tail)) if tail else ""))
    dur, real_sr, peak = wav_stats(out)
    if dur <= 0.05:
        raise ValueError(f"出来的音频太短（{dur:.2f}s）")
    if peak < 0.01:
        raise ValueError(f"出来的是静音（峰值 {peak:.3f}）")
    elapsed = time.time() - t0
    warn = [x for x in err.splitlines() if "⚠" in x]
    return {"audio_path": str(out), "sample_rate": real_sr,
            "dur": round(dur, 2), "elapsed": round(elapsed, 2),
            "rtf": round(elapsed / dur, 2) if dur else 0.0,
            "peak": round(peak, 3), "voice": voice,
            "warnings": len(warn)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--tts-root", default=DEFAULT_ROOT,
                    help="rustlarynx 仓库根目录（当 cwd 用，相对词典路径靠它）")
    ap.add_argument("--exe", default="", help="larynx.exe 完整路径（默认自动找）")
    ap.add_argument("--sr", type=int, default=44100, help="采样率：44100 / 16000")
    ap.add_argument("--mood", default="neutral",
                    help="情绪：neutral/sad/joy/anger/fear/puzzle")
    ap.add_argument("--nat2", dest="nat2", action="store_true", default=True,
                    help="自然度 v2（默认开：治电音/沙沙/声调僵硬）")
    ap.add_argument("--no-nat2", dest="nat2", action="store_false")
    args, _unknown = ap.parse_known_args()

    t0 = time.time()
    root = Path(args.tts_root or DEFAULT_ROOT)
    exe = resolve_exe(root, args.exe)
    if exe is None:
        emit({"id": 0, "ok": False,
              "error": f"找不到 larynx.exe（在 {root} 下找 target\\release\\larynx.exe）"})
        return 2

    # 声线清单（N1-C2d-1）：静态 KNOWN_VOICES ∪ config 里 larynx ready ∪ 引擎 presets。
    # 长驻期间配置可能更新：请求遇到未知声线时会再刷新一次。
    known = accepted_voices(exe, root)

    dict_path = root / "data" / "phrases_zh.json"
    eng_dic = root / "data" / "cmudict_en.json"
    lts = root / "data" / "lts_en_demo.json"

    voice = (args.voice or DEFAULT_VOICE).strip()
    if voice not in known:
        log(f"音色 {voice} 不在已知清单里，仍按它试（失败会自动退回 {DEFAULT_VOICE}）")

    ver = ""
    try:
        r = subprocess.run([str(exe), "--version"], capture_output=True, timeout=15)
        ver = (r.stdout or b"").decode("utf-8", "replace").strip()
    except Exception as e:
        log(f"读版本失败（不影响合成）：{type(e).__name__}")

    emit({"event": "ready", "engine": "larynx", "voice": voice,
          "exe": str(exe), "version": ver, "sr": args.sr, "nat2": args.nat2,
          "mood": args.mood, "load_sec": round(time.time() - t0, 2)})
    log(f"就绪：{ver} / exe={exe} / voice={voice} / sr={args.sr} / nat2={args.nat2}")

    # 从 buffer 读、自己按 UTF-8 解码：不依赖控制台代码页（中文 Windows 上是 cp936，
    # 直接迭代 sys.stdin 会把送进来的中文解成替换字符，表现成"引擎说没解析出音素"）。
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            log(f"看不懂的请求：{line[:120]}")
            continue
        rid = req.get("id")
        text = clean_text(str(req.get("text") or ""))
        out = Path(str(req.get("out") or ""))
        v = str(req.get("voice") or voice).strip() or voice
        if v not in known and v != voice:
            # 长驻期间配置/引擎声线可能刚更新：未知时现刷新一次再判定
            known = accepted_voices(exe, root)
            if v not in known and v != voice:
                # 未知音色：保留中文日志并回退到启动音色（默认行为不变）
                log(f"请求里的音色 {v} 不认识（不是 larynx 的已知声线），改用 {voice}")
                v = voice

        if not text:
            emit({"id": rid, "ok": False, "error": "要念的文字是空的", "voice": v})
            continue
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT]
            log(f"文字超过 {MAX_TEXT} 字，截断后合成")
        if not str(out):
            emit({"id": rid, "ok": False, "error": "请求里没给 out 路径", "voice": v})
            continue

        t1 = time.time()
        try:
            try:
                r = synthesize(exe, root, text, out, v, nat2=args.nat2,
                               sr=args.sr, mood=args.mood, dict_path=dict_path,
                               eng_dic=eng_dic, lts=lts)
            except ValueError as e:
                if v == DEFAULT_VOICE:
                    raise
                log(f"音色 {v} 合成失败（{e}），退回 {DEFAULT_VOICE} 重试一次")
                r = synthesize(exe, root, text, out, DEFAULT_VOICE, nat2=args.nat2,
                               sr=args.sr, mood=args.mood, dict_path=dict_path,
                               eng_dic=eng_dic, lts=lts)
            emit({"id": rid, "ok": True, **r})
            log(f"id={rid} {r['dur']}s / 用时 {r['elapsed']}s / RTF {r['rtf']} / "
                f"峰值 {r['peak']} / voice {r['voice']}")
        except Exception as e:
            msg = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
            emit({"id": rid, "ok": False, "error": _safe(msg), "voice": v,
                  "elapsed": round(time.time() - t1, 2)})
            log(f"id={rid} 失败：{msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
