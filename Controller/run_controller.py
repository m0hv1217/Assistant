#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Controller 启动入口

用法：
    cd /d "E:\\...\\Assistant\\Controller"
    python run_controller.py
    python run_controller.py --no-cv                     # 不订阅 CV
    python run_controller.py --no-asr                    # 不订阅 ASR
    python run_controller.py --no-browser                # 不自动打开浏览器

    # LLM 集成
    python run_controller.py                             # 默认：调 :8080 纯文本
    python run_controller.py --no-llm                    # 不调 LLM，只打印 prompt
    python run_controller.py --llm-url http://127.0.0.1:8080
    python run_controller.py --vision-llm                # 视觉 LLM 模式
    python run_controller.py --vision-llm --llm-model Qwen3-VL-4B

    # P2：短句过滤 + 就绪等待
    python run_controller.py --min-text-len 2
    python run_controller.py --llm-ready-timeout 60
    python run_controller.py --llm-sync                  # 同步调用（回退模式）

    # 视觉 LLM 模式会通知 CV 服务禁用 YOLO/annotator/affect，
    # 释放显存给视觉模型用。人脸识别始终保留（构建 prompt 用）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from Controller.controller import Controller, ControllerConfig


def main():
    parser = argparse.ArgumentParser(description="家庭助手控制器")

    # ---- 上游 URL ----
    parser.add_argument("--cv-url", default=None,
                        help="CV SSE URL（默认 http://127.0.0.1:8100/events）")
    parser.add_argument("--asr-url", default=None,
                        help="ASR SSE URL（默认 http://127.0.0.1:8201/events）")

    # ---- 服务启用开关 ----
    parser.add_argument("--no-cv", action="store_true",
                        help="不订阅 CV 服务（CV 未启动时使用）")
    parser.add_argument("--no-asr", action="store_true",
                        help="不订阅 ASR 服务（ASR 未启动时使用）")
    # 2026-12-04：没有任何输入源时 Controller 会 10 秒后自己退出，
    # 于是 /api/solo/{llm,tts} 这种单项测试还没等到模型预热就被打断。
    # 加这个开关：只跑单项能力（solo）时让它留着不退出。默认关。
    parser.add_argument("--keep-alive", action="store_true",
                        help="没有输入源也不退出（单测 /api/solo/* 时用）")

    # ---- 其他 ----
    parser.add_argument("--no-affect-dedup", action="store_true")
    parser.add_argument("--no-webui", action="store_true",
                        help="禁用 WebUI")
    parser.add_argument("--no-browser", action="store_true",
                        help="不自动打开浏览器")
    parser.add_argument("--webui-port", type=int, default=8095)

    # ---- LLM ----
    parser.add_argument("--llm-url", default=None,
                        help="LLM base URL（默认 http://127.0.0.1:8080）")
    parser.add_argument("--llm-model", default="",
                        help="LLM 模型名（空 = 用服务端默认）")
    parser.add_argument("--llm-api-key", default="",
                        help="外部 OpenAI 兼容 API 的密钥（本地后端留空）")
    parser.add_argument("--llm-external", action="store_true",
                        help="外部后端：不启动本地模型，直接连 --llm-url")
    parser.add_argument("--no-intent", action="store_true",
                        help="关闭语音意图整理（默认开启：碎句先拼成一句再回答）")
    parser.add_argument("--context-turns", type=int, default=None,
                        help="保留最近几轮对话（0 = 不保留，默认 10）")
    parser.add_argument("--context-ttl", type=float, default=None,
                        help="对话存活秒数（默认 300）")
    parser.add_argument("--no-stream", action="store_true",
                        help="关闭打字流式上屏（一次性返回）")
    parser.add_argument("--no-vision-auto", action="store_true",
                        help="不自动启用视觉（模型支持也不开；隐私或省显存时用）")
    parser.add_argument("--vision-llm", action="store_true",
                        help="视觉 LLM 模式（通知 CV 禁用 YOLO/annotator/affect）")
    # ---- 手机节点（目-MU 网关）：留空 = 完全不知道手机的存在，行为与以前逐字相同 ----
    parser.add_argument("--phone-url", default="",
                        help="手机网关地址（如 http://127.0.0.1:8099；留空=不接手机）")
    parser.add_argument("--no-phone-vision", action="store_true",
                        help="不把手机实时画面作为视觉抓帧来源（默认会用）")
    parser.add_argument("--no-llm", action="store_true",
                        help="不调用 LLM（只打印 prompt 到终端）")
    parser.add_argument("--llm-max-tokens", type=int, default=120,
                        help="最大生成 token 数（默认 256）")
    parser.add_argument("--llm-temperature", type=float, default=0.7,
                        help="采样温度（默认 0.7）")
    parser.add_argument("--llm-timeout", type=float, default=60.0,
                        help="LLM 请求超时（秒，默认 60）")

    # ---- P2：短句过滤 + 就绪等待 ----
    parser.add_argument("--min-text-len", type=int, default=None,
                        help="触发 LLM 的最小有效字数（默认 2）")
    parser.add_argument("--llm-ready-timeout", type=float, default=None,
                        help="等待 LLM 就绪的最长秒数（默认 60）")
    parser.add_argument("--llm-sync", action="store_true",
                        help="同步调用 LLM（默认异步单 worker，忙时丢弃）")

    # ---- TTS 播报 ----
    parser.add_argument("--no-tts", action="store_true",
                        help="不播报（默认用 env-ai 的 MOSS-TTS 播报）")
    parser.add_argument("--tts-device", default=None,
                        help="发声设备名（部分匹配，留空=自动挑真实声卡）")
    parser.add_argument("--tts-voice", default=None,
                        help="音色，默认 Xiaoyu（可选 Yuewen / Lingyu）")
    parser.add_argument("--tts-no-play", action="store_true",
                        help="只合成不播放（调试用）")
    parser.add_argument("--tts-python", default=None,
                        help="TTS 用的 python（默认 env-ai 的 python）")
    parser.add_argument("--tts-root", default=None,
                        help="TTS 项目根目录")
    parser.add_argument("--tts-engine", default="moss",
                        help="TTS 引擎：moss（默认，CPU）或 gsv（GPT-SoVITS，显卡）")
    parser.add_argument("--tts-worker", default=None,
                        help="TTS worker 脚本路径（留空按引擎自动取）")

    args = parser.parse_args()

    # ========================================================
    # 构造配置
    # ========================================================
    cfg = ControllerConfig()

    # ---- 上游 URL ----
    if args.cv_url:
        cfg.cv_events_url = args.cv_url
    if args.asr_url:
        cfg.asr_events_url = args.asr_url

    # ---- 服务启用 ----
    if args.no_cv:
        cfg.enable_cv = False
    if args.no_asr:
        cfg.enable_asr = False
    if args.keep_alive:
        cfg.keep_alive_no_source = True

    # ---- 其他 ----
    if args.no_affect_dedup:
        cfg.affect_dedup = False
    if args.no_webui:
        cfg.webui_enabled = False
    if args.no_browser:
        cfg.webui_open_browser = False
    cfg.webui_port = args.webui_port

    # ---- LLM ----
    if args.no_llm:
        cfg.llm_enabled = False
    if args.llm_url:
        cfg.llm_base_url = args.llm_url
    cfg.llm_model = args.llm_model
    cfg.llm_api_key = getattr(args, "llm_api_key", "") or ""
    cfg.llm_external = bool(getattr(args, "llm_external", False))
    if getattr(args, "no_intent", False):
        cfg.intent_enabled = False
    if args.context_turns is not None:
        cfg.llm_context_turns = max(0, int(args.context_turns))
    if args.context_ttl is not None:
        cfg.llm_context_ttl_sec = max(0.0, float(args.context_ttl))
    if getattr(args, "no_stream", False):
        cfg.llm_stream = False
    cfg.llm_vision_mode = args.vision_llm
    if getattr(args, "no_vision_auto", False):
        cfg.llm_vision_auto = False
    cfg.llm_max_tokens = args.llm_max_tokens
    cfg.llm_temperature = args.llm_temperature
    cfg.llm_timeout = args.llm_timeout

    # ---- P2 ----
    if args.min_text_len is not None:
        cfg.min_text_len = args.min_text_len
    if args.llm_ready_timeout is not None:
        cfg.llm_ready_timeout = args.llm_ready_timeout
    if args.llm_sync:
        cfg.llm_async = False

    # ---- TTS 引擎解析：引擎名 → python / worker / 根目录 ----
    # 参数放在 config/tts_voices.json 里，加新引擎不用改代码。
    _tts_engine = (getattr(args, "tts_engine", "") or "moss").strip().lower()
    _reg = {}
    _reg_path = Path(__file__).resolve().parent.parent / "config" / "tts_voices.json"
    if _reg_path.is_file():
        try:
            with open(_reg_path, encoding="utf-8") as _f:
                _reg = json.load(_f)
        except Exception as _e:
            print(f"[TTS] 读音色清单失败：{type(_e).__name__}: {_e}")

    if _tts_engine != "moss":
        _eng = (_reg.get("engines") or {}).get(_tts_engine) or {}
        if not _eng:
            print(f"[TTS] 引擎 {_tts_engine} 不在音色清单里，退回 MOSS")
            _tts_engine = "moss"
        else:
            if _eng.get("python"):
                cfg.tts_python = _eng["python"]
            if _eng.get("worker"):
                cfg.tts_worker = _eng["worker"]
            if _eng.get("tts_root"):
                cfg.tts_root = _eng["tts_root"]
            print(f"[TTS] 引擎={_tts_engine}（{_eng.get('label', '')}）")

    # 音色要和引擎对得上：注册表里的音色各自属于某个引擎，MOSS 的音色则不在注册表里
    #（它是从 MOSS 运行时代码扫出来的）。对不上就用这个引擎的默认音色，别让它静默失败。
    _voices = _reg.get("voices") or {}
    _eng_cfg = (_reg.get("engines") or {}).get(_tts_engine) or {}

    def _voice_engine(v: str) -> str:
        return str((_voices.get(v) or {}).get("engine") or "")

    def _engine_default_voice() -> str:
        d = str(_eng_cfg.get("voice") or "").strip()
        if d:
            return d
        for k, item in _voices.items():
            if str(item.get("engine") or "gsv") == _tts_engine and item.get("ready"):
                return k
        return ""

    if args.tts_voice:
        if _tts_engine == "moss":
            # MOSS 的 16 个音色是从它运行时代码里扫出来的，不在注册表里 ——
            # 所以"注册表查不到"不等于"这个音色不对"。只有确定是别的引擎的
            # 音色时才换回 MOSS 默认（2026-12-04 修：原来一律换掉，用户选的
            # 非默认 MOSS 音色会被静默覆盖成 Yuewen）。
            _w = _voice_engine(args.tts_voice)
            if _w and _w != "moss":
                _def = _engine_default_voice() or "Yuewen"
                print(f"[TTS] 音色 {args.tts_voice} 属于 {_w}（不是 MOSS 的），"
                      f"MOSS 下改用 {_def}")
                args.tts_voice = _def
        else:
            if _voice_engine(args.tts_voice) != _tts_engine:
                _def = _engine_default_voice()
                _w = _voice_engine(args.tts_voice)
                print(f"[TTS] 音色 {args.tts_voice} 不属于 {_tts_engine}"
                      f"（{'属于 ' + _w if _w else '注册表里没有它，可能是 MOSS 音色'}），"
                      f"改用 {_def or '默认音色'}")
                if _def:
                    args.tts_voice = _def

    # ---- TTS ----
    if args.no_tts:
        cfg.tts_enabled = False
    if args.tts_voice:
        cfg.tts_voice = args.tts_voice
    if getattr(args, "tts_device", None):
        cfg.tts_device = args.tts_device
    if args.tts_no_play:
        cfg.tts_play = False
    if args.tts_python:
        cfg.tts_python = args.tts_python
    if args.tts_root:
        cfg.tts_root = args.tts_root
    if getattr(args, "tts_worker", None):
        cfg.tts_worker = args.tts_worker

    # ---- 手机节点：只有显式给了地址才接线，否则 cfg 保持默认（空/关）----
    _phone_url = str(getattr(args, "phone_url", "") or "").strip().rstrip("/")
    if _phone_url:
        cfg.phone_brief_url = _phone_url + "/brief"
        cfg.phone_snapshot_url = _phone_url + "/snapshot.jpg"
        cfg.phone_vision = not bool(getattr(args, "no_phone_vision", False))
        print(f"[手机] 接上手机网关：{_phone_url}"
              f"（背景摘要 开；画面 {'开' if cfg.phone_vision else '关'}）")
    else:
        cfg.phone_brief_url = ""
        cfg.phone_vision = False
        cfg.phone_snapshot_url = ""

    # ========================================================
    # 启动
    # ========================================================
    ctrl = Controller(cfg)
    ctrl.start()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")