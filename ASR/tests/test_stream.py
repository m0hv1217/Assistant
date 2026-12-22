"""Stream ASR 测试脚本（支持语言选择 + audio_affect 事件展示 + 时间戳）

先启动服务：
    python run_stream_service.py

再跑：
    python tests/test_stream.py --source system --seconds 15
    python tests/test_stream.py --source system --language zh --seconds 30
    python tests/test_stream.py --source mic --device-id 0 --language en
"""
from __future__ import annotations

import argparse
import json
import time

import requests


# ============================================================
# 时间戳工具（纯 ASCII，兼容 Windows 终端）
# ============================================================

def _ts() -> str:
    """返回 [HH:MM:SS.mmm]"""
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


# ============================================================
# 事件展示
# ============================================================

def fmt_asr(event: dict) -> str:
    """格式化 ASR partial / final 事件"""
    t = event.get("type", "?")
    tag = "部分" if t == "partial" else "完整"
    text = event.get("text", "")
    seq = event.get("seq", "?")
    source = event.get("source", "")
    src_tag = f" [{source}]" if source else ""
    return f"  {_ts()}  [{tag}]{src_tag} #{seq}  {text}"


def fmt_ser(event: dict) -> str:
    """格式化 audio_affect 事件"""
    emo = event.get("emotion", "?")
    v = event.get("valence", 0.0)
    a = event.get("arousal", 0.0)
    d = event.get("dominance", 0.5)
    inten = event.get("intensity", 0.0)
    dur = event.get("duration_sec", 0.0)
    events = event.get("events", [])
    evt_str = ",".join(events) if events else "-"
    text = event.get("text", "")
    text_str = ""
    if text:
        t = text if len(text) <= 30 else text[:27] + "..."
        text_str = f'  text="{t}"'
    return (f"  {_ts()}  [情感] #{event.get('seq', '?')}  "
            f"{emo:<9s} v={v:+.2f} a={a:.2f} d={d:.2f} "
            f"int={inten:.2f} dur={dur:.1f}s  events={evt_str}{text_str}")


# ============================================================
# 主流程
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="Stream ASR 测试（含 SER）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", default="http://127.0.0.1:8201")
    parser.add_argument("--source", default="system",
                        choices=["mic", "system"])
    parser.add_argument("--device-id", type=int, default=None)

    parser.add_argument(
        "--model", default=None,
        choices=[
            "nemotron-3.5-560ms",
            "nemotron-3.5-320ms",
            "nemotron-560ms",
            "nemotron-160ms",
            "paraformer-streaming-zh-en",
            "sherpa-onnx-streaming-paraformer-bilingual-zh-en",
            "sherpa-onnx-paraformer-zh",
            "sensevoice",
        ],
        help="模型名；不传则用服务端 config 默认",
    )

    parser.add_argument("--language", default="auto",
                        choices=["auto", "en", "zh", "ja", "ko", "yue"],
                        help="识别语言（默认 auto）")
    parser.add_argument("--seconds", type=float, default=15.0)
    parser.add_argument("--show-ser", action="store_true", default=True,
                        help="展示 audio_affect 事件（默认开启）")
    parser.add_argument("--no-ser", dest="show_ser", action="store_false",
                        help="不展示 audio_affect 事件")
    args = parser.parse_args()

    base = args.url.rstrip("/")

    # ---- 1. 健康检查 ----
    print(f"\n{_ts()} [1] GET {base}/health")
    r = requests.get(f"{base}/health", timeout=5)
    print(f"    {r.status_code}  {r.json()}")

    # ---- 2. 启动会话 ----
    print(f"\n{_ts()} [2] POST {base}/start  "
          f"source={args.source}  language={args.language}  "
          f"model={args.model or '(服务端默认)'}")
    payload = {
        "source": args.source,
        "device_id": args.device_id,
        "language": args.language,
    }
    if args.model is not None:
        payload["model"] = args.model

    try:
        r = requests.post(f"{base}/start", json=payload, timeout=30)
    except Exception as e:
        print(f"     请求失败: {e}")
        return

    print(f"    {r.status_code}  {r.json()}")
    if not r.json().get("ok"):
        print(f"     启动失败: {r.json().get('message')}")
        return

    session_info = r.json()
    print(f"    session_id={session_info.get('session_id')}  "
          f"model={session_info.get('model')}  "
          f"language={session_info.get('language')}")

    # ---- 3. 订阅 SSE ----
    print(f"\n{_ts()} [3] GET {base}/events  （订阅 {args.seconds}s）")
    print("  " + "-" * 76)

    t0 = time.time()
    n_partial = 0
    n_final = 0
    n_ser = 0

    try:
        with requests.get(f"{base}/events", stream=True,
                          timeout=args.seconds + 10) as r:
            print(f"  {_ts()}  连接: {r.status_code}")
            for line in r.iter_lines(decode_unicode=True):
                if time.time() - t0 > args.seconds:
                    break
                if not line or not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:])
                except Exception:
                    continue

                t = event.get("type")

                if t == "hello":
                    print(f"  {_ts()}  [连接] session={event.get('session_id')}  "
                          f"model={event.get('model')}  "
                          f"source={event.get('source')}")

                elif t == "partial":
                    n_partial += 1
                    print(fmt_asr(event))

                elif t == "final":
                    n_final += 1
                    print(fmt_asr(event))

                elif t == "audio_affect":
                    n_ser += 1
                    if args.show_ser:
                        print(fmt_ser(event))

                elif t == "error":
                    print(f"  {_ts()}  [错误] {event.get('message')}")

    except KeyboardInterrupt:
        print("\n  [中断]")

    print("  " + "-" * 76)
    print(f"  {_ts()}  收到 {n_partial} 个 partial  +  "
          f"{n_final} 个 final  +  "
          f"{n_ser} 个 audio_affect")

    # ---- 4. 状态查询 ----
    print(f"\n{_ts()} [4] GET {base}/status")
    try:
        r = requests.get(f"{base}/status", timeout=5)
        print(f"    {r.status_code}  {r.json()}")
    except Exception as e:
        print(f"     {e}")

    # ---- 5. 停止 ----
    print(f"\n{_ts()} [5] POST {base}/stop")
    try:
        r = requests.post(f"{base}/stop", timeout=5)
        print(f"    {r.status_code}  {r.json()}")
    except Exception as e:
        print(f"     {e}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")