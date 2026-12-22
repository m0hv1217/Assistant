#!/usr/bin/env python
# -*- coding: utf-8 -*-
r"""
check_audio.py
音频诊断工具（合并版）：实时电平（level）/ 采集链路诊断（stream）

合并自两个旧脚本，原有能力全部保留：
    utils/check_audio_level.py   → 本工具 level 模式
                                   （sounddevice / soundcard 自己开设备，实时电平）
    tests/check_stream_audio.py  → 本工具 stream 模式
                                   （复用 ASR/stream/capture.py 的 MicCapture / LoopbackCapture，
                                     走的就是 Stream ASR 正在用的那条采集路径）

用法：
    cd /d "E:\...\Assistant\ASR"

    # 不带任何参数：打印帮助 + 两种用法示例
    python utils\check_audio.py

    # ========== level 模式（实时电平）==========

    # 列出所有设备（含 hostapi / 通道数 / 采样率）
    python utils\check_audio.py level --list

    # 交互式选择设备后测试
    python utils\check_audio.py level --pick

    # 按名字模糊匹配（避免记设备编号）
    python utils\check_audio.py level --device-name "Realtek" --source mic
    python utils\check_audio.py level --device-name "Baseus"   --source system

    # 用设备编号测试
    python utils\check_audio.py level --device-id 2 --source system

    # 快速扫描：逐个 loopback 设备各测 2 秒（找哪个真在响）
    python utils\check_audio.py level --scan --seconds 2

    # 保存录音
    python utils\check_audio.py level --source system --save test.wav

    # ========== stream 模式（采集链路诊断）==========

    # 运行前请先停掉 Stream ASR 服务（避免设备被占用）：
    #   Ctrl+C 停掉 python run_stream_service.py

    # 默认：loopback（系统内录），10 秒
    python utils\check_audio.py stream

    # 麦克风
    python utils\check_audio.py stream --source mic

    # 指定设备编号
    python utils\check_audio.py stream --source system --device-id 0

    # 改时长
    python utils\check_audio.py stream --seconds 15

    # 只打印最终统计（不逐块打印）
    python utils\check_audio.py stream --quiet

参数对照（两边无法一一对应的参数，各自模式的 --help 里也写明了）：
    两个模式同名且语义一致：--source  --device-id  --seconds  --sr
    level 模式独有：--list  --pick  --scan  --device-name  --save
    stream 模式独有：--chunk-ms  --quiet  --silent-threshold
    两套电平条渲染（宽度 50 / 40、字符不同）按原脚本各自保留，未做统一。

旧入口仍然可用（转发脚本，行为不变）：
    python utils/check_audio_level.py  ...   → 本工具 level 模式
    python tests/check_stream_audio.py ...   → 本工具 stream 模式
"""

from __future__ import annotations

import argparse
import sys
import time
import wave
from pathlib import Path

import numpy as np

# ASR/ 根目录：stream 模式据此把 ASR/ 加入 sys.path，以便 import stream.capture
_ASR_ROOT = Path(__file__).resolve().parent.parent


# ============================================================
# 响度工具 —— level 模式原样保留（来自 check_audio_level.py）
# ============================================================

def db_bar(db: float, width: int = 50) -> str:
    """把 dB 值渲染成 ASCII 条。

    -80 dB 映射到空条，0 dB 映射到满条。
    使用 ASCII 字符（# 和 -），避免 Windows GBK 终端下特殊字符乱码。
    """
    db = max(-80.0, min(0.0, db))
    ratio = (db + 80) / 80
    filled = int(width * ratio)
    bar = "#" * filled + "-" * (width - filled)
    return f"  [{bar}] {db:6.1f} dB"


def calc_db(audio_int16: np.ndarray) -> float:
    x = audio_int16.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return max(-80.0, 20.0 * np.log10(rms + 1e-12))


def calc_db_float(data: np.ndarray) -> float:
    """soundcard 返回的 float32 [-1,1]"""
    rms = float(np.sqrt(np.mean(data.astype(np.float32) ** 2)))
    return max(-80.0, 20.0 * np.log10(rms + 1e-12))


def save_wav(chunks, sr: int, path: Path):
    audio = np.concatenate(chunks)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(audio.tobytes())
    print(f"  [保存] {path}")
    print(f"  [播放验证] start \"{path}\"")


# ============================================================
# 响度工具 —— stream 模式原样保留（来自 check_stream_audio.py）
# ============================================================

def calc_db_stream(audio_int16: np.ndarray) -> float:
    """int16 音频块 → dB（-80 ~ 0）"""
    if audio_int16 is None or len(audio_int16) == 0:
        return -80.0
    x = audio_int16.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(x * x)))
    return max(-80.0, 20.0 * np.log10(rms + 1e-12))


def db_bar_stream(db: float, width: int = 40) -> str:
    """把 dB 转成可视化进度条"""
    db = max(-80.0, min(0.0, db))
    ratio = (db + 80) / 80
    filled = int(width * ratio)
    bar = "█" * filled + "·" * (width - filled)
    if db > -20:
        mark = ""
    elif db > -35:
        mark = ""
    elif db > -50:
        mark = ""
    else:
        mark = ""
    return f"{mark} [{bar}] {db:6.1f} dB"


# ============================================================
# 设备枚举（level 模式）
# ============================================================

def list_mic_devices() -> list[dict]:
    """返回所有麦克风设备（含 hostapi 信息）"""
    try:
        import sounddevice as sd
    except ImportError:
        return []

    devices = sd.query_devices()
    hostapis = sd.query_hostapis()
    out = []
    for i, d in enumerate(devices):
        if d.get("max_input_channels", 0) > 0:
            api = ""
            try:
                api = hostapis[d["hostapi"]]["name"]
            except Exception:
                pass
            out.append({
                "index": i,
                "name": d["name"],
                "hostapi": api,
                "in_channels": d["max_input_channels"],
                "sample_rate": int(d.get("default_samplerate", 0)),
                "type": "mic",
            })
    return out


def list_loopback_devices() -> list[dict]:
    """返回所有播放设备（loopback 源）"""
    try:
        import soundcard as sc
    except ImportError:
        return []

    out = []
    try:
        default_name = sc.default_speaker().name
    except Exception:
        default_name = None

    for i, s in enumerate(sc.all_speakers()):
        out.append({
            "index": i,
            "name": s.name,
            "hostapi": "soundcard",
            "in_channels": "?",
            "sample_rate": "?",
            "type": "loopback",
            "is_default": (s.name == default_name),
        })
    return out


def all_devices() -> list[dict]:
    """混合列表：mic + loopback"""
    return list_mic_devices() + list_loopback_devices()


def print_device_list():
    print()
    print("=" * 78)
    print(" 麦克风设备（sounddevice）")
    print("=" * 78)
    mics = list_mic_devices()
    if not mics:
        print("  [无 / sounddevice 未安装]")
    else:
        for d in mics:
            print(f"  [mic #{d['index']:>3}] {d['name']}")
            print(f"            API: {d['hostapi']}  "
                  f"in={d['in_channels']}  sr={d['sample_rate']}")

    print()
    print("=" * 78)
    print(" 播放设备 / loopback 源（soundcard）")
    print("=" * 78)
    loops = list_loopback_devices()
    if not loops:
        print("  [无 / soundcard 未安装]")
    else:
        for d in loops:
            mark = " <- 默认" if d.get("is_default") else ""
            print(f"  [loop #{d['index']:>3}] {d['name']}{mark}")
    print()


# ============================================================
# 设备匹配（level 模式）
# ============================================================

def match_device_by_name(name: str, source: str) -> dict | None:
    """按名字模糊匹配设备。source: mic / system"""
    name_l = name.lower()
    candidates = list_mic_devices() if source == "mic" else list_loopback_devices()

    # 精确匹配优先
    for d in candidates:
        if d["name"] == name:
            return d

    # 包含匹配
    matched = [d for d in candidates if name_l in d["name"].lower()]
    if not matched:
        return None
    if len(matched) > 1:
        print(f"[设备匹配] '{name}' 匹配到多个，使用第一个：")
        for m in matched:
            print(f"  - [{m['type']} #{m['index']}] {m['name']}")
    return matched[0]


def pick_device_interactive() -> dict | None:
    """交互式让用户选择设备"""
    print_device_list()

    print("选择设备类型：")
    print("  [1] 麦克风（sounddevice）")
    print("  [2] 播放设备 loopback（soundcard）")
    src_in = input("选择 [回车 = 1]: ").strip() or "1"

    if src_in == "2":
        devices = list_loopback_devices()
        source = "system"
    else:
        devices = list_mic_devices()
        source = "mic"

    if not devices:
        print("[错误] 该类别下没有可用设备")
        return None

    print()
    for d in devices:
        mark = " <- 默认" if d.get("is_default") else ""
        print(f"  [{d['index']:>3}] {d['name']}{mark}")
    print()

    while True:
        raw = input("输入设备编号（回车 = 第一个，q = 取消）: ").strip()
        if raw in ("q", "quit", "exit"):
            return None
        if raw == "":
            return devices[0]
        if raw.isdigit():
            idx = int(raw)
            for d in devices:
                if d["index"] == idx:
                    d["source"] = source
                    return d
            print(f"[错误] 编号 {idx} 不在列表中")
        else:
            print("[错误] 请输入数字编号")


# ============================================================
# 麦克风测试（level 模式）
# ============================================================

def test_mic(seconds: float, device_id: int | None,
             save_path: Path | None, sr: int = 16000,
             quiet: bool = False):
    import sounddevice as sd

    # 采样率适配
    actual_sr = sr
    try:
        sd.check_input_settings(device=device_id, samplerate=sr,
                                channels=1, dtype="int16")
    except Exception:
        try:
            info = sd.query_devices(device_id)
            actual_sr = int(info.get("default_samplerate", 48000))
        except Exception:
            actual_sr = 48000

    # 打印设备信息
    try:
        info = sd.query_devices(device_id)
        name = info.get("name", "?")
    except Exception:
        name = "默认设备"

    chunk_ms = 100
    chunk_samples = int(actual_sr * chunk_ms / 1000)

    if not quiet:
        print()
        print("=" * 78)
        print(f" 麦克风测试")
        print(f" 设备: {name}")
        print(f" 编号: {device_id if device_id is not None else '默认'}  "
              f"| 采样率: {actual_sr} Hz  | 时长: {seconds}s")
        print("=" * 78)
        print("  提示：请对着麦克风说话")
        print()

    all_chunks = []
    t0 = time.time()
    peak_db = -80.0
    n_chunks = 0

    try:
        while time.time() - t0 < seconds:
            audio = sd.rec(chunk_samples, samplerate=actual_sr, channels=1,
                           dtype="int16", device=device_id)
            sd.wait()
            audio_1d = audio.reshape(-1)
            all_chunks.append(audio_1d)

            db = calc_db(audio_1d)
            peak_db = max(peak_db, db)
            n_chunks += 1

            if not quiet:
                print(db_bar(db))
    except KeyboardInterrupt:
        print("\n  [中断]")

    if not quiet:
        print()
        print("=" * 78)
        print(f"  采集 {n_chunks} 块，峰值 {peak_db:.1f} dB")

        if peak_db < -60:
            print("   结论：几乎没有声音输入！")
            print("     排查：麦克风静音 / 设备选错 / 系统权限未开启")
        elif peak_db < -45:
            print("   结论：有微弱声音（音量偏小或距离较远）")
        else:
            print("   结论：采集正常，有清晰声音输入")

        if save_path and all_chunks:
            save_wav(all_chunks, actual_sr, save_path)
        print("=" * 78)
        print()

    return peak_db


# ============================================================
# Loopback 测试（level 模式）
# ============================================================

def test_loopback(seconds: float, device_id: int | None,
                  save_path: Path | None, sr: int = 16000,
                  quiet: bool = False):
    try:
        import soundcard as sc
    except ImportError:
        print("[错误] 缺少 soundcard: pip install soundcard")
        return -80.0

    import warnings
    warnings.filterwarnings("ignore", message=".*data discontinuity.*")

    speakers = sc.all_speakers()
    if device_id is None or device_id < 0 or device_id >= len(speakers):
        speaker = sc.default_speaker()
    else:
        speaker = speakers[device_id]

    mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)

    chunk_ms = 100
    chunk_samples = int(sr * chunk_ms / 1000)

    if not quiet:
        print()
        print("=" * 78)
        print(f" Loopback 测试")
        print(f" 设备: {speaker.name}")
        print(f" 编号: {device_id if device_id is not None else '默认'}  "
              f"| 采样率: {sr} Hz  | 时长: {seconds}s")
        print("=" * 78)
        print("    请务必先播放音频！loopback 采的是播放设备的声音")
        print("      推荐：播放 YouTube 英语视频 / 本地 mp3")
        print()

    all_chunks = []
    t0 = time.time()
    peak_db = -80.0
    n_chunks = 0

    try:
        with mic.recorder(samplerate=sr, channels=1) as rec:
            while time.time() - t0 < seconds:
                data = rec.record(numframes=chunk_samples)
                if data is None or len(data) == 0:
                    continue
                if data.ndim > 1:
                    data = data.mean(axis=1)

                audio_16 = np.clip(data * 32767, -32768, 32767).astype(np.int16)
                all_chunks.append(audio_16)

                db = calc_db_float(data)
                peak_db = max(peak_db, db)
                n_chunks += 1

                if not quiet:
                    print(db_bar(db))
    except KeyboardInterrupt:
        print("\n  [中断]")

    if not quiet:
        print()
        print("=" * 78)
        print(f"  采集 {n_chunks} 块，峰值 {peak_db:.1f} dB")

        if peak_db < -60:
            print("   结论：几乎没有声音输入！")
            print("     排查：")
            print("       1. 真的在播放音频吗？（YouTube/本地音乐）")
            print("       2. 系统音量是否为 0？")
            print("       3. 播放设备选对了吗？（--device-id N 换一个）")
            print("       4. 蓝牙耳机连接正常吗？")
        elif peak_db < -45:
            print("   结论：有微弱声音（音量偏小）")
        else:
            print("   结论：采集正常，有清晰声音输入")

        if save_path and all_chunks:
            save_wav(all_chunks, sr, save_path)
        print("=" * 78)
        print()

    return peak_db


# ============================================================
# 扫描模式（level 模式）
# ============================================================

def scan_all(seconds: float, sr: int = 16000):
    """逐个 loopback 设备快速测试，找出哪个真在响"""
    print()
    print("=" * 78)
    print(f" 扫描模式：逐个 loopback 设备测试 {seconds}s")
    print("=" * 78)
    print("    请先播放音频")
    print()

    devices = list_loopback_devices()
    if not devices:
        print("  [错误] 没有可用的 loopback 设备")
        return

    results = []
    for d in devices:
        print(f"\n--- [{d['index']}] {d['name']} ---")
        peak = test_loopback(seconds, d["index"], None, sr, quiet=False)
        results.append((d["index"], d["name"], peak))

    # 汇总
    print()
    print("=" * 78)
    print(" 扫描结果")
    print("=" * 78)
    results.sort(key=lambda x: x[2], reverse=True)
    for idx, name, peak in results:
        if peak > -45:
            mark = "[OK]  "
        elif peak > -60:
            mark = "[LOW] "
        else:
            mark = "[FAIL]"
        print(f"  {mark} [{idx:>3}] {name:<40s} 峰值 {peak:6.1f} dB")
    print()
    if results and results[0][2] > -45:
        print(f"   建议使用：[{results[0][0]}] {results[0][1]}")
    print("=" * 78)
    print()


# ============================================================
# level 模式入口（原 check_audio_level.py 的 main）
# ============================================================

def run_level(args) -> int:
    # --- 模式分发 ---
    if args.list:
        print_device_list()
        return 0

    if args.scan:
        scan_all(args.seconds, args.sr)
        return 0

    save_path = Path(args.save) if args.save else None

    if args.pick:
        picked = pick_device_interactive()
        if picked is None:
            return 0
        source = picked.get("source", args.source)
        device_id = picked["index"]
        print(f"\n[已选择] [{picked['type']} #{device_id}] {picked['name']}")
        if source == "mic":
            test_mic(args.seconds, device_id, save_path, args.sr)
        else:
            test_loopback(args.seconds, device_id, save_path, args.sr)
        return 0

    # --- 按名字匹配 ---
    device_id = args.device_id
    if args.device_name:
        d = match_device_by_name(args.device_name, args.source)
        if d is None:
            print(f"[错误] 未找到匹配 '{args.device_name}' 的{args.source}设备")
            print("       用 --list 查看所有设备")
            return 0
        device_id = d["index"]
        print(f"[设备匹配] [{d['type']} #{device_id}] {d['name']}")

    # --- 常规测试 ---
    if args.source == "mic":
        test_mic(args.seconds, device_id, save_path, args.sr)
    else:
        test_loopback(args.seconds, device_id, save_path, args.sr)
    return 0


# ============================================================
# stream 模式（原 check_stream_audio.py 的 main）
# ============================================================

def _import_capture():
    """延迟导入 stream.capture：--help 与 level 模式都不需要它。"""
    if str(_ASR_ROOT) not in sys.path:
        sys.path.insert(0, str(_ASR_ROOT))
    try:
        from stream.capture import MicCapture, LoopbackCapture
    except ImportError as e:
        print(f"[FATAL] 无法导入 stream.capture: {e}")
        print("       请确认在 ASR/ 目录下运行本脚本")
        return None, None
    return MicCapture, LoopbackCapture


def run_stream(args) -> int:
    MicCapture, LoopbackCapture = _import_capture()
    if MicCapture is None:
        return 1

    print()
    print("=" * 78)
    print(" Stream ASR 采集路径 · 音量检测")
    print("=" * 78)
    print(f" 音源:   {args.source}")
    print(f" 设备:   {args.device_id if args.device_id is not None else '默认'}")
    print(f" 时长:   {args.seconds}s")
    print(f" 采样率: {args.sr} Hz")
    print(f" 块大小: {args.chunk_ms} ms")
    print("=" * 78)

    if args.source == "system":
        print("   请务必先播放音频（YouTube / 本地 mp3 / 系统提示音）")
    else:
        print("   请对着麦克风说话")
    print()

    # ---- 创建采集（与 Stream ASR 用同一个类）----
    if args.source == "system":
        capture = LoopbackCapture(
            sample_rate=args.sr,
            chunk_ms=args.chunk_ms,
            device_index=args.device_id,
        )
    else:
        capture = MicCapture(
            sample_rate=args.sr,
            chunk_ms=args.chunk_ms,
            device=args.device_id,
        )

    # ---- 统计状态 ----
    state = {
        "peak_db": -80.0,
        "sum_db": 0.0,
        "n_chunks": 0,
        "n_silent": 0,
        "n_overflow": 0,
    }
    start_time = time.time()
    last_print_time = [0.0]

    def on_audio(audio: np.ndarray):
        """采集回调：统计 + 打印"""
        state["n_chunks"] += 1
        db = calc_db_stream(audio)
        state["peak_db"] = max(state["peak_db"], db)
        state["sum_db"] += db
        if db < args.silent_threshold:
            state["n_silent"] += 1
        # 检测削波（数字满量程）
        if audio is not None and len(audio) > 0:
            if np.max(np.abs(audio.astype(np.int32))) >= 32760:
                state["n_overflow"] += 1

        # 逐块打印（节流：每 0.2s 最多一次）
        now = time.time()
        if not args.quiet and (now - last_print_time[0]) >= 0.2:
            last_print_time[0] = now
            elapsed = now - start_time
            print(f" [{elapsed:5.1f}s] {db_bar_stream(db)}")

    # ---- 启动采集 ----
    print("[启动] 打开采集...")
    ok = capture.start(on_audio)
    if not ok:
        print()
        print("=" * 78)
        print("  采集启动失败")
        print("=" * 78)
        print(f" 最近错误: {capture.last_error or '(无)'}")
        print()
        print(" 排查：")
        print("   1. Stream ASR 服务还在跑吗？先 Ctrl+C 停掉它")
        print("   2. 设备被其他程序占用？关掉钉钉/腾讯会议/浏览器")
        print("   3. 设备编号对吗？先跑 python utils\\check_audio.py level --list")
        return 1

    # ---- 等待 ----
    try:
        time.sleep(args.seconds)
    except KeyboardInterrupt:
        print("\n [中断]")

    # ---- 停止 ----
    capture.stop()

    # ---- 汇总 ----
    n = state["n_chunks"]
    avg_db = (state["sum_db"] / n) if n > 0 else -80.0
    silent_ratio = (state["n_silent"] / n * 100) if n > 0 else 100.0

    print()
    print("=" * 78)
    print(" 汇总")
    print("=" * 78)
    print(f" 采集块数:    {n}  "
          f"（约 {n * args.chunk_ms / 1000:.1f}s 音频）")
    print(f" 峰值音量:    {state['peak_db']:6.1f} dB")
    print(f" 平均音量:    {avg_db:6.1f} dB")
    print(f" 静音块占比:  {silent_ratio:5.1f}% "
          f"（阈值 {args.silent_threshold:.0f} dB）")
    if state["n_overflow"] > 0:
        print(f" 削波块数:    {state['n_overflow']} "
              f"（音量过大，可能失真）")
    print(f" 重连次数:    {capture.reopen_count}")
    if capture.last_error:
        print(f" 最近错误:    {capture.last_error}")

    # ---- 结论 ----
    print()
    print("=" * 78)
    print(" 结论")
    print("=" * 78)

    if n == 0:
        print("  完全没收到任何音频块")
        print()
        print(" → 采集根本没启动成功，或设备一直不可用")
        print("   检查 capture.last_error 和上面的重连次数")
        return 1

    if state["peak_db"] < -60:
        print("  采集端几乎没有声音！")
        print()
        print(" 【这是采集端的问题，不是 ASR 引擎的问题】")
        print()
        print(" 排查清单：")
        if args.source == "system":
            print("   1. 真的在播放音频吗？（网页/播放器确认音量 > 0）")
            print("   2. 系统音量是否为 0？静音了吗？")
            print("   3. 播放设备选对了吗？")
            print("      → 跑 python utils\\check_audio.py level --scan --seconds 2")
            print("      → 找出真正在响的那个 loopback，用 --device-id 指定")
            print("   4. 蓝牙耳机连接正常吗？（蓝牙有时会抖动）")
        else:
            print("   1. 麦克风被静音了吗？（Windows 声音设置）")
            print("   2. 麦克风权限开了吗？（设置 → 隐私 → 麦克风）")
            print("   3. 设备选对了吗？")
            print("      → 跑 python utils\\check_audio.py level --list")
            print("      → 用 --device-id 指定正确的麦克风")
        return 1

    if state["peak_db"] < -45:
        print("   有微弱声音（可能音量偏小或距离远）")
        print(f"    峰值 {state['peak_db']:.1f} dB")
        print()
        print(" → 采集端能收到声音，但信号弱。")
        print("   ASR 可能识别不稳，SER 可能识别不出情绪。")
        print("   建议提高音量或靠近麦克风。")
        return 0

    print("  采集端正常，有清晰声音输入")
    print(f"    峰值 {state['peak_db']:.1f} dB  "
          f"平均 {avg_db:.1f} dB")
    print()
    print(" → 采集端没问题。如果 Stream ASR 仍不出事件，")
    print("   说明问题在引擎/管道，而不是采集。")
    print()
    print(" 检查：")
    print("   1. Stream ASR 服务是否真的启动了？")
    print("      → python run_stream_service.py")
    print("   2. 会话是否启动成功？")
    print("      → curl -X POST http://127.0.0.1:8201/start -H \"Content-Type: application/json\" -d \"{\\\"source\\\":\\\"system\\\"}\"")
    print("   3. 看服务日志有没有报错：")
    print("      → data\\logs\\stream_asr.log")
    return 0


# ============================================================
# 入口
# ============================================================

_TOP_EPILOG = r"""
用法示例（两个模式）：
  python utils\check_audio.py level     # 实时电平：直接开麦克风/loopback，逐块刷电平条
                                        # （等价于旧的 python utils\check_audio_level.py）
  python utils\check_audio.py stream    # 采集链路诊断：复用 Stream ASR 的 MicCapture/LoopbackCapture
                                        # （等价于旧的 python tests\check_stream_audio.py）

各模式参数：
  level  模式：--list  --pick  --scan  --source  --device-id  --device-name
               --seconds  --sr  --save
  stream 模式：--source  --device-id  --seconds  --sr  --chunk-ms  --quiet
               --silent-threshold
  两个模式同名同义：--source / --device-id / --seconds / --sr
"""

_LEVEL_EPILOG = r"""
说明：
  参数名与原 utils/check_audio_level.py 完全一致，旧用法可直接把脚本名换成
  "utils\check_audio.py level" 继续用（旧的 utils/check_audio_level.py 仍可运行，
  它会自动转发到本模式）。

本模式独有、stream 模式没有的参数：
  --list  --pick  --scan  --device-name  --save

stream 模式独有的参数（本模式不适用）：
  --chunk-ms  --quiet  --silent-threshold
  （level 模式的块大小固定 100ms，已在原脚本里写死；逐块电平条始终打印）
"""

_STREAM_EPILOG = r"""
说明：
  参数名与原 tests/check_stream_audio.py 完全一致，旧用法可直接把脚本名换成
  "utils\check_audio.py stream" 继续用（旧的 tests/check_stream_audio.py 仍可运行，
  它会自动转发到本模式）。

  运行前请先停掉 Stream ASR 服务（避免设备被占用）：Ctrl+C 停掉
  python run_stream_service.py

本模式独有、level 模式没有的参数：
  --chunk-ms  --quiet  --silent-threshold

level 模式独有的参数（本模式不适用）：
  --list  --pick  --scan  --device-name  --save
  （本模式走 stream.capture，只认设备编号 --device-id，不做按名字匹配，
    也不带 WAV 保存）
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_audio.py",
        description="音频诊断工具（合并版）：level = 实时电平，stream = 采集链路诊断",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_TOP_EPILOG,
    )
    sub = parser.add_subparsers(dest="mode", metavar="{level,stream}")

    # ---- level 模式：原 check_audio_level.py 的参数，全部同名 ----
    p_level = sub.add_parser(
        "level",
        help="实时电平显示（原 utils/check_audio_level.py）",
        description="实时电平显示：用 sounddevice / soundcard 直接开设备，逐块打印电平条",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_LEVEL_EPILOG,
    )
    p_level.add_argument("--list", action="store_true",
                         help="列出所有设备")
    p_level.add_argument("--pick", action="store_true",
                         help="交互式选择设备")
    p_level.add_argument("--scan", action="store_true",
                         help="批量扫描所有 loopback 设备")
    p_level.add_argument("--source", choices=["mic", "system"],
                         default="system", help="音源类型")
    p_level.add_argument("--device-id", type=int, default=None,
                         help="设备编号")
    p_level.add_argument("--device-name", type=str, default=None,
                         help="按名字模糊匹配设备")
    p_level.add_argument("--seconds", type=float, default=10.0,
                         help="采集时长")
    p_level.add_argument("--sr", type=int, default=16000,
                         help="采样率")
    p_level.add_argument("--save", default=None,
                         help="保存 WAV 文件路径")

    # ---- stream 模式：原 check_stream_audio.py 的参数，全部同名 ----
    p_stream = sub.add_parser(
        "stream",
        help="采集链路诊断（原 tests/check_stream_audio.py）",
        description="走 Stream ASR 的采集路径，只打印音频块音量",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_STREAM_EPILOG,
    )
    p_stream.add_argument("--source", choices=["mic", "system"],
                          default="system", help="音源类型（默认 system）")
    p_stream.add_argument("--device-id", type=int, default=None,
                          help="设备编号（不加则用默认设备）")
    p_stream.add_argument("--seconds", type=float, default=10.0,
                          help="采集时长（秒）")
    p_stream.add_argument("--sr", type=int, default=16000,
                          help="采样率（默认 16000）")
    p_stream.add_argument("--chunk-ms", type=int, default=100,
                          help="音频块大小（毫秒）")
    p_stream.add_argument("--quiet", action="store_true",
                          help="只打印最终统计，不逐块打印")
    p_stream.add_argument("--silent-threshold", type=float, default=-55.0,
                          help="静音判定阈值（dB），默认 -55")

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "mode", None):
        # 不带参数：打印帮助（含两种用法示例）+ 一句提示
        parser.print_help()
        print()
        print("提示：请在命令后加 level 或 stream 选择模式（上面「用法示例」有两条照抄即可）。")
        return 0

    if args.mode == "level":
        return run_level(args)
    return run_stream(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[中断]")
        sys.exit(130)
