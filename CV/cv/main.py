"""CV 服务入口 —— FastAPI 应用"""
from __future__ import annotations

import logging
import os
import shutil
import threading
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from cv.api import build_router
from cv.api.deps import (
    get_service, start_camera, stop_camera, stop_annotator,
)
from cv.config import ASSISTANT_ROOT, CV_ROOT, load_config, DATA_DIR


# ============================================================
# 日志
# ============================================================

def _setup_logging():
    log_dir = DATA_DIR / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "cv_service.log"

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    file_handler.setFormatter(fmt)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)

    for name in ["uvicorn", "uvicorn.error", "uvicorn.access", "cv"]:
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(file_handler)
        if name == "uvicorn":
            logger.addHandler(console_handler)

    print(f"[CV] 日志文件: {log_file}")


# ============================================================
# insightface 目录整理
# ============================================================

def _normalize_insightface_layout():
    try:
        cfg = load_config()
        root = cfg.insightface_root
    except Exception as e:
        print(f"[CV] 目录整理跳过: {e}")
        return
    if not root.exists():
        return

    target_parent = root / "models"
    target_parent.mkdir(exist_ok=True)

    moved = 0
    for item in root.iterdir():
        if not item.is_dir():
            continue
        if item.name in ("models", "addons", "__pycache__"):
            continue
        has_onnx = any(item.glob("*.onnx"))
        if not has_onnx:
            continue
        target = target_parent / item.name
        if target.exists():
            continue
        print(f"[CV] 迁移模型: {item.name} → models/{item.name}")
        try:
            shutil.move(str(item), str(target))
            moved += 1
        except Exception as e:
            print(f"[CV] 迁移失败 {item.name}: {e}")

    if moved:
        print(f"[CV] 共迁移 {moved} 个模型目录")


# ============================================================
# B1：affect 后台就绪监听（不阻塞 lifespan）
# ============================================================

def _start_affect_ready_watcher(svc):
    """后台线程：等 affect worker 就绪后打印一行日志。

    不阻塞 lifespan —— 让 CV 服务尽早 ready 接受连接。

    为什么要这样做（B1 修复）：
        affect（py-feat）首次加载需 5-10 秒（CUDA kernel 编译 +
        ResNet18 权重），若在 lifespan 里阻塞，CV 需 ~15s 才能
        接受连接，导致 start_all.py 启动的 Controller 首轮连不上。
        改为后台监听后，CV 秒级 ready；affect 未就绪期间
        detect_all() 返回的 affect 字段为 None，前端已兼容
        （显示"暂无"）。
    """
    def _watch():
        try:
            _ready_to = float(getattr(svc.cfg.affect, "ready_timeout_sec", 180.0) or 180.0)
            ready = svc.wait_affect_ready(timeout=_ready_to)
            if ready:
                print("[CV] affect 已就绪")
            else:
                print("[CV] affect 未就绪（不影响人脸识别）")
        except Exception as e:
            print(f"[CV] affect 就绪监听异常: "
                  f"{type(e).__name__}: {e}")

    threading.Thread(
        target=_watch,
        daemon=True,
        name="affect-ready-watcher",
    ).start()


# ============================================================
# lifespan
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    _setup_logging()

    print("[CV] 启动中，整理模型目录...")
    _normalize_insightface_layout()

    print("[CV] 加载 FaceService...")
    svc = get_service()
    print("[CV] FaceService 已就绪")

    # ---- 摄像头：提前启动（不阻塞 affect）----
    if not os.environ.get("CV_NO_CAMERA"):
        ok = start_camera(camera_id=0, target_fps=5.0)
        if ok:
            print("[CV] 摄像头采集已启动")
        else:
            print("[CV] 摄像头启动失败（API 仍可用）")

    # ---- YOLO / 标注器：默认不启动 ----
    # 需要时通过 WebUI 的「启动 YOLO」按钮 → POST /yolo/start
    print("[CV] YOLO / 标注器未启动（默认）")
    print("[CV] 提示：需要时点击 WebUI 的『启动 YOLO』按钮，")
    print("[CV]       或 POST /yolo/start 动态启用（人体 + 姿态 + 物体）")

    # ---- affect：不阻塞，后台线程预热（B1 修复）----
    if svc.affect_worker is not None:
        print("[CV] affect 正在后台加载（不阻塞服务就绪）")
        _start_affect_ready_watcher(svc)
    else:
        print("[CV] affect 未启用（配置关闭或初始化失败）")

    # ---- 到这里所有关键资源已就绪，CV 可以接受连接 ----
    print("[CV] 服务就绪，可以接受连接")
    print("[CV]   视觉模式可切换：POST /vision-mode/enable | disable")

    yield

    # ========================================================
    # 关闭
    # ========================================================
    print("[CV] 关闭中...")

    # 如果处于视觉模式，提示一下
    try:
        from cv.api.deps import vision_mode_status
        st = vision_mode_status()
        if st.get("vision_mode"):
            print("[CV]   （当前处于视觉模式，关闭时 affect 不会重启）")
    except Exception:
        pass

    stop_annotator()
    stop_camera()
    if svc.affect_worker is not None:
        svc.affect_worker.stop()
    print("[CV] 关闭")


# ============================================================
# 应用
# ============================================================

def create_app() -> FastAPI:
    app = FastAPI(
        title="CV Service",
        description="本地家庭助手 - 计算机视觉模块",
        version="0.9.0",   # v0.8.0 → v0.9.0：新增视觉模式
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 先注册业务路由
    # （含 webui.router 的 GET / → HTML 首页；
    #   以及 routes_vision.router 的 /vision-mode/* 端点）
    app.include_router(build_router())

    # --------------------------------------------------------
    # 服务自描述端点
    #
    # 说明：原代码把 JSON 端点列表挂在 "/" 上，但 build_router() 里
    #       webui.router 已经注册了 GET / 返回 HTML 页面，FastAPI
    #       取第一个匹配，所以 JSON 版本永远不会被调用。
    #
    #       现在把它挪到 "/info"，避免与 HTML 首页冲突，同时保留
    #       "curl /info 拿到全部端点清单" 的便利。
    # --------------------------------------------------------
    @app.get("/info", include_in_schema=False)
    def info():
        return {
            "service": "CV",
            "version": "0.9.0",
            "docs": "/docs",
            "webui": "/",
            "endpoints": [
                # ---- 健康 / 统计 ----
                "GET    /health",
                "GET    /stats",
                "GET    /info",
                # ---- 人脸 ----
                "POST   /recognize",
                "POST   /register",
                "GET    /persons",
                "DELETE /persons/{name}",
                "POST   /reload",
                # ---- SSE / 快照 ----
                "GET    /events",
                "GET    /snapshot",
                "GET    /snapshot/faces",
                "GET    /snapshot/pose",
                "GET    /snapshot/skeleton",
                "GET    /snapshot/objects",
                "GET    /snapshot/hands",
                # ---- YOLO 动态启停 ----
                "POST   /yolo/start",
                "POST   /yolo/stop",
                "GET    /yolo/status",
                # ---- YOLO 独立可视化窗口 ----
                "GET    /yolo-view",
                # ---- 视觉模式（供视觉 LLM 使用）----
                "POST   /vision-mode/enable",
                "POST   /vision-mode/disable",
                "GET    /vision-mode/status",
                # ---- 摄像头控制 ----
                "POST   /camera/start",
                "POST   /camera/stop",
                "GET    /camera/status",
            ],
        }

    return app


app = create_app()