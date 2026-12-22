"""人脸注册核心逻辑（可复用模块）

从 tests/test_register.py 与 tests/test_auto_register.py 提炼而来：
CLI（tools/register_face.py、tools/register_face_auto.py）与将来的 API
共用这里的实现，CLI 自己只做参数解析。

对外入口：
    register(name, image=None, ...)             注册总入口（图片 / 摄像头）
    register_from_image(image_path, name, ...)  从图片文件注册
    register_from_camera(name, ...)             摄像头单帧注册
    register_auto(name, interval_ms, poses, ...) 引导式 5 姿势自动注册
    recognize_from_image(image_path, ...)       识别单张图片（含可视化）
    list_persons(...)                           列出已注册的人
    delete_person(name, ...)                    删除一个人

设计约定：
    - 复用 cv.config.load_config 与 cv.face.service.FaceService，
      不复制它们的实现；
    - 文本输出走 log 回调（默认 print），画面显示走 display 回调
      （默认 cv2.imshow + waitKey），画面绘制走 renderer 回调；
    - 默认回调 = 旧脚本的行为，所以 CLI 直接调用即与原来完全一致；
      将来的 HTTP API 传入 no-op 回调即可无窗口复用同一套逻辑。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np
from PIL import Image, ImageDraw

from cv.config import load_config
from cv.face.service import FaceService
from cv.utils import draw_text_cn, _load_font


# ============================================================
# 姿势引导定义
# ============================================================
POSES = [
    {
        "key": "front",
        "label": "正对镜头",
        "hint": "请正对镜头，保持自然表情",
        "duration": 2.0,      # 秒
    },
    {
        "key": "left",
        "label": "向左转头",
        "hint": "请缓慢向左转头（你的左侧），保持 2 秒",
        "duration": 2.0,
    },
    {
        "key": "right",
        "label": "向右转头",
        "hint": "请缓慢向右转头（你的右侧），保持 2 秒",
        "duration": 2.0,
    },
    {
        "key": "up",
        "label": "微微抬头",
        "hint": "请微微抬起头，保持 2 秒",
        "duration": 2.0,
    },
    {
        "key": "down",
        "label": "微微低头",
        "hint": "请微微低下头，保持 2 秒",
        "duration": 2.0,
    },
]

# 过滤阈值
MIN_DET_SCORE = 0.5           # 检测分低于此丢弃
DUPLICATE_SIM = 0.98          # 与已采样本相似度高于此视为重复（同一帧的近似）
MIN_FACE_SIZE = 80            # 人脸框最小边长（像素）


# ============================================================
# 服务与回调的默认实现
# ============================================================
def _get_service(service: Optional[FaceService] = None,
                 config=None) -> FaceService:
    """复用传入的 FaceService；没有传入就用 load_config() 新建一个"""
    if service is not None:
        return service
    return FaceService(config=config or load_config())


def _show_frame(window: str, frame) -> int:
    """默认显示方式：弹窗显示一帧并取一个按键（0-255）"""
    cv2.imshow(window, frame)
    return cv2.waitKey(1) & 0xFF


# ============================================================
# 绘制：注册画面（摄像头注册）
# ============================================================
def _draw_register_frame(frame, faces, name: str):
    """在注册画面上绘制中文提示"""
    for f in faces:
        x1, y1, x2, y2 = f.bbox
        color = (0, 200, 0) if f.is_live else (0, 0, 220)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)

        # 性别 + 年龄 + 检测分
        label = f"{f.gender} {f.age}岁  {f.det_score:.2f}"
        frame = draw_text_cn(
            frame, label,
            (x1 + 6, max(0, y1 - 34)),
            font_size=22,
            color=(255, 255, 255),
            bg_color=color,
        )

    # 顶部提示
    top_msg = f"正在注册: {name}   |   按 空格 拍照   |   按 Q 取消"
    frame = draw_text_cn(
        frame, top_msg,
        (12, 12),
        font_size=24,
        color=(255, 255, 255),
        bg_color=(50, 50, 50),
    )

    # 如果没有检测到人脸，提示
    if not faces:
        frame = draw_text_cn(
            frame, "未检测到人脸，请靠近镜头",
            (12, 60),
            font_size=20,
            color=(255, 255, 255),
            bg_color=(180, 60, 60),
        )

    return frame


# ============================================================
# 绘制：自动注册的横幅 / 进度条 / 人脸标签
# ============================================================
def draw_banner(frame, main_text: str, sub_text: str = "",
                bg=(40, 40, 40), fg=(255, 255, 255)):
    h, w = frame.shape[:2]
    frame = draw_text_cn(
        frame, main_text, (16, 16),
        font_size=32, color=fg, bg_color=bg, padding=8,
    )
    if sub_text:
        frame = draw_text_cn(
            frame, sub_text, (16, 68),
            font_size=22, color=(230, 230, 230), bg_color=bg, padding=6,
        )
    return frame


def draw_progress_bar(frame, ratio: float, y: int = None,
                      color=(0, 200, 100)):
    h, w = frame.shape[:2]
    if y is None:
        y = h - 40
    bar_h = 20
    margin = 40
    bar_w = w - 2 * margin
    x0 = margin

    # 底色
    cv2.rectangle(frame, (x0, y), (x0 + bar_w, y + bar_h),
                  (80, 80, 80), -1)
    # 进度
    filled = int(bar_w * max(0.0, min(1.0, ratio)))
    cv2.rectangle(frame, (x0, y), (x0 + filled, y + bar_h),
                  color, -1)
    return frame


def draw_face_overlay(frame, faces):
    """在每张人脸上画框 + 中文标签"""
    for f in faces:
        x1, y1, x2, y2 = f.bbox
        color = (0, 200, 0) if f.is_live else (0, 0, 220)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        label = f"{f.gender} {f.age}岁  {f.det_score:.2f}"
        frame = draw_text_cn(
            frame, label,
            (x1 + 6, max(0, y1 - 32)),
            font_size=20, color=(255, 255, 255), bg_color=color,
        )
    return frame


# ============================================================
# 去重：判断当前 embedding 是否与已采样本太像
# ============================================================
def is_duplicate(emb: np.ndarray, collected: list[np.ndarray],
                 threshold: float = DUPLICATE_SIM) -> bool:
    if not collected:
        return False
    q = emb / (np.linalg.norm(emb) + 1e-9)
    for e in collected:
        e = e / (np.linalg.norm(e) + 1e-9)
        if float(np.dot(q, e)) >= threshold:
            return True
    return False


# ============================================================
# 绘制：识别结果（recognize 子命令）
# ============================================================
def _draw_recognize_frame(frame, results):
    """识别结果可视化（中文）"""
    for r in results:
        x1, y1, x2, y2 = r["bbox"]

        if r["is_known"]:
            color = (0, 200, 0)
        elif r["is_live"]:
            color = (0, 140, 255)
        else:
            color = (0, 0, 220)

        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)

        if r["is_known"]:
            line1 = f"{r['name']} ({r['similarity']:.2f})"
        else:
            line1 = f"陌生人 ({r['similarity']:.2f})"
        line2 = f"{r['gender']} {r['age']}岁"

        # 用 PIL 预估文字尺寸
        f1 = _load_font(24)
        f2 = _load_font(18)
        tmp = Image.new("RGB", (1, 1))
        d = ImageDraw.Draw(tmp)
        b1 = d.textbbox((0, 0), line1, font=f1)
        b2 = d.textbbox((0, 0), line2, font=f2)
        w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
        w2, h2 = b2[2] - b2[0], b2[3] - b2[1]

        box_w = max(w1, w2) + 16
        box_h = h1 + h2 + 16

        cv2.rectangle(frame,
                      (x1, max(0, y1 - box_h)),
                      (x1 + box_w, y1),
                      color, -1)

        frame = draw_text_cn(
            frame, line1,
            (x1 + 8, max(0, y1 - box_h + 6)),
            font_size=24, color=(255, 255, 255),
        )
        frame = draw_text_cn(
            frame, line2,
            (x1 + 8, max(0, y1 - box_h + 6 + h1 + 4)),
            font_size=18, color=(255, 255, 255),
        )

    return frame


# ============================================================
# 注册：从图片
# ============================================================
def register_from_image(image_path, name: str, *,
                        service: Optional[FaceService] = None,
                        config=None,
                        log: Callable[[str], None] = print):
    """从图片文件注册一个人。

    与旧 `register --image` 分支一致：读不到图打印「[错误] 无法读取 …」，
    注册结果原样打印「[注册结果] {…}」。
    返回 svc.register(...) 的结果字典；失败返回 None。
    """
    svc = _get_service(service, config)
    name = (name or "").strip()
    if not name:
        log("[错误] name 不能为空")
        return None

    img = cv2.imread(str(image_path))
    if img is None:
        log(f"[错误] 无法读取 {image_path}")
        return None
    res = svc.register(name, img)
    log(f"\n[注册结果] {res}")
    return res


# ============================================================
# 注册：从摄像头（单帧，空格拍照）
# ============================================================
def register_from_camera(name: str, camera_id: int = 0, *,
                         service: Optional[FaceService] = None,
                         config=None,
                         log: Callable[[str], None] = print,
                         display: Optional[Callable[[str, object], int]] = None,
                         renderer: Optional[Callable] = None):
    """摄像头注册：按空格拍照、按 Q/ESC 取消。

    返回注册信息字典；用户取消或没有采到人脸返回 None。
    """
    svc = _get_service(service, config)
    name = (name or "").strip()
    if not name:
        log("[错误] name 不能为空")
        return None

    display = display or _show_frame
    renderer = renderer or _draw_register_frame

    # ---------- 从摄像头注册 ----------
    cap = cv2.VideoCapture(camera_id, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap = cv2.VideoCapture(camera_id)
    if not cap.isOpened():
        log("[错误] 无法打开摄像头")
        return None

    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)

    log(f"\n[摄像头注册] {name}")
    log("  按 空格 拍照注册，按 Q 取消\n")

    captured = None
    while True:
        ret, frame = cap.read()
        if not ret:
            break
        faces = svc.detector.detect(frame)
        frame = renderer(frame, faces, name)

        key = display("Register", frame)

        if key == ord(' '):
            if faces:
                captured = faces
                break
            else:
                log("  [提示] 未检测到人脸，请正对镜头")
        elif key in (ord('q'), ord('Q'), 27):
            break

    cap.release()
    cv2.destroyAllWindows()

    if captured is None:
        log("[取消]")
        return None

    # 用已检测到的人脸直接注册（避免二次检测）
    face = max(captured, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))

    emb_path, count = svc.store.append(name, face.embedding)
    svc.db.upsert(name, face.gender, face.age, str(emb_path), count)
    svc.reload()

    log(f"\n[注册成功] {name}  {face.gender}  {face.age}岁  "
        f"样本数={count}  det={face.det_score:.3f}")
    log(f"[提示] 多角度注册能提高识别率，建议再跑 2-3 次同名注册")

    return {
        "ok": True,
        "name": name,
        "gender": face.gender,
        "age": face.age,
        "num_samples": count,
        "det_score": face.det_score,
    }


# ============================================================
# 注册：引导式多姿势自动注册
# ============================================================
def register_auto(name: str, interval_ms: int = 500,
                  poses: Optional[list] = None, *,
                  camera_id: int = 0,
                  per_pose: int = 2,
                  pre_countdown: float = 3.0,
                  service: Optional[FaceService] = None,
                  config=None,
                  log: Callable[[str], None] = print,
                  display: Optional[Callable[[str, object], int]] = None):
    """引导式自动注册：按 poses 依次采集，最后一次性写入。

    interval_ms 为拍照间隔（毫秒），poses 默认用模块里的 POSES。
    返回注册信息字典；没有采到有效样本时返回 None。
    """
    poses = list(POSES) if poses is None else list(poses)
    interval = interval_ms / 1000.0

    log(f"\n[自动注册] 姓名: {name}")
    log(f"[参数] 拍照间隔 {int(interval*1000)}ms，每种姿势最多 {per_pose} 张")
    log(f"[引导] 共 {len(poses)} 种姿势，全程约 "
        f"{sum(p['duration'] for p in poses) + pre_countdown:.0f} 秒\n")

    svc = _get_service(service, config)
    display = display or _show_frame

    cap = cv2.VideoCapture(camera_id, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap = cv2.VideoCapture(camera_id)
    if not cap.isOpened():
        log(f"[错误] 无法打开摄像头 #{camera_id}")
        return None

    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)

    collected_embs: list[np.ndarray] = []
    collected_meta: list[dict] = []      # 每个样本对应的信息
    pose_stats = {p["key"]: 0 for p in poses}

    # ---------- 准备倒计时 ----------
    log(f"[准备] {int(pre_countdown)} 秒后开始，请站到镜头前...")
    t0 = time.time()
    while time.time() - t0 < pre_countdown:
        ret, frame = cap.read()
        if not ret:
            break
        remain = pre_countdown - (time.time() - t0)
        frame = draw_banner(frame,
                            f"准备中... {int(remain)+1}",
                            f"目标: {name}")
        frame = draw_progress_bar(frame, 1 - remain / pre_countdown,
                                  color=(0, 180, 255))
        if display("Auto Register", frame) in (ord('q'), 27):
            cap.release()
            cv2.destroyAllWindows()
            log("[取消]")
            return None

    # ---------- 逐姿势采集 ----------
    total_duration = sum(p["duration"] for p in poses)
    elapsed = 0.0
    start_all = time.time()

    for p_idx, pose in enumerate(poses):
        log(f"\n[姿势 {p_idx+1}/{len(poses)}] {pose['label']}")

        pose_start = time.time()
        pose_deadline = pose_start + pose["duration"]
        last_capture = 0.0

        while time.time() < pose_deadline:
            ret, frame = cap.read()
            if not ret:
                break

            now = time.time()
            faces = svc.detector.detect(frame)

            # 是否该拍照
            should_capture = (now - last_capture) >= interval
            captured_this_frame = None

            if should_capture and faces and pose_stats[pose["key"]] < per_pose:
                # 选最大人脸
                face = max(faces, key=lambda f: (f.bbox[2]-f.bbox[0]) *
                                               (f.bbox[3]-f.bbox[1]))
                fw = face.bbox[2] - face.bbox[0]
                fh = face.bbox[3] - face.bbox[1]

                if face.det_score < MIN_DET_SCORE:
                    log(f"  跳过: 检测分 {face.det_score:.2f} 太低")
                elif min(fw, fh) < MIN_FACE_SIZE:
                    log(f"  跳过: 人脸太小 ({fw}x{fh})")
                elif not face.is_live:
                    log(f"  跳过: 活体检测未通过")
                elif is_duplicate(face.embedding, collected_embs):
                    log(f"  跳过: 与已有样本过于相似")
                else:
                    collected_embs.append(face.embedding)
                    collected_meta.append({
                        "pose": pose["key"],
                        "gender": face.gender,
                        "age": face.age,
                        "det_score": face.det_score,
                    })
                    pose_stats[pose["key"]] += 1
                    captured_this_frame = face
                    last_capture = now
                    log(f"  已采集 [{pose_stats[pose['key']]}/{per_pose}] "
                        f"det={face.det_score:.2f}")

            # ---- 绘制 UI ----
            vis = frame.copy()
            vis = draw_face_overlay(vis, faces)

            remain = max(0.0, pose_deadline - now)
            main = f"{pose['label']}  ({int(remain)+1})"
            sub = pose["hint"]
            vis = draw_banner(vis, main, sub)

            # 计数
            count_txt = f"已采集: {pose_stats[pose['key']]}/{per_pose}   总样本: {len(collected_embs)}"
            vis = draw_text_cn(vis, count_txt, (16, 120),
                               font_size=20, color=(255, 255, 255),
                               bg_color=(40, 40, 40))

            # 全流程进度条
            overall = (sum(pose_stats.values()) /
                       max(1, len(poses) * per_pose))
            vis = draw_progress_bar(vis, overall)

            key = display("Auto Register", vis)
            if key in (ord('q'), 27):
                cap.release()
                cv2.destroyAllWindows()
                log("\n[用户取消]")
                return None

        # 该姿势结束
        log(f"  {pose['label']} 完成: "
            f"{pose_stats[pose['key']]}/{per_pose}")

    # ---------- 结束采集 ----------
    cap.release()
    cv2.destroyAllWindows()

    # ---------- 写入 ----------
    if not collected_embs:
        log("\n[失败] 没有采集到任何有效样本")
        return None

    log(f"\n[写入] 共 {len(collected_embs)} 个样本，正在保存...")

    # 用所有样本的均值和最高检测分的样本做元信息
    best_idx = int(np.argmax([m["det_score"] for m in collected_meta]))
    gender = collected_meta[best_idx]["gender"]
    age = collected_meta[best_idx]["age"]

    # 逐个 append（会自动堆叠到同名 .npy）
    for emb in collected_embs:
        emb_path, count = svc.store.append(name, emb)

    # 更新 DB（用最终 count）
    svc.db.upsert(name, gender, age, str(emb_path), count)
    svc.reload()

    # ---------- 汇报 ----------
    log("\n" + "=" * 60)
    log(f"[注册成功] {name}  {gender}  {age}岁")
    log(f"[样本数]   {count}")
    log(f"[姿势分布]")
    for p in poses:
        n = pose_stats[p["key"]]
        bar = "█" * n
        log(f"   {p['label']:<10s}  {bar:<6s} {n}")
    log("=" * 60)

    # 提示可用性
    if count < 3:
        log("\n[建议] 样本数偏少，识别率可能不高。")
        log("       可以再跑一次同名注册追加样本。")
    else:
        log(f"\n[提示] 现在可以运行 python tests/test_camera.py 测试实时识别")

    return {
        "ok": True,
        "name": name,
        "gender": gender,
        "age": age,
        "num_samples": count,
        "pose_stats": dict(pose_stats),
    }


# ============================================================
# 注册总入口：有 image 走图片，否则走摄像头
# ============================================================
def register(name: str, image=None, *,
             service: Optional[FaceService] = None,
             config=None,
             log: Callable[[str], None] = print,
             display: Optional[Callable[[str, object], int]] = None,
             renderer: Optional[Callable] = None):
    """对应旧 `register` 子命令：--image 给图片，不给就用摄像头"""
    svc = _get_service(service, config)
    name = (name or "").strip()
    if not name:
        log("[错误] name 不能为空")
        return None

    if image:
        return register_from_image(image, name, service=svc, log=log)

    return register_from_camera(name, service=svc, log=log,
                                display=display, renderer=renderer)


# ============================================================
# 识别 / 管理
# ============================================================
def recognize_from_image(image_path, *,
                         service: Optional[FaceService] = None,
                         config=None,
                         log: Callable[[str], None] = print):
    """识别单张图片：打印结果、保存 <原名>_result.jpg、尝试弹窗显示"""
    svc = _get_service(service, config)
    if not image_path:
        log("[错误] 需要 --image")
        return None

    img = cv2.imread(str(image_path))
    if img is None:
        log(f"[错误] 无法读取 {image_path}")
        return None

    results = svc.recognize(img)
    log(f"\n[识别] {image_path}")
    log(f"[识别] 检测到 {len(results)} 张人脸")
    for i, r in enumerate(results):
        tag = r["name"] if r["is_known"] else "陌生人"
        log(f"  [{i}] {tag}  sim={r['similarity']:.3f}  "
            f"{r['gender']} {r['age']}岁  det={r['det_score']:.2f}  "
            f"live={r['is_live']}")

    # 可视化 + 保存
    vis = _draw_recognize_frame(img.copy(), results)
    out_path = Path(image_path).with_name(Path(image_path).stem + "_result.jpg")
    cv2.imwrite(str(out_path), vis)
    log(f"\n[输出] 已保存: {out_path}")

    # 尝试显示窗口
    try:
        cv2.imshow("Recognize", vis)
        log("[提示] 按任意键关闭窗口")
        cv2.waitKey(0)
        cv2.destroyAllWindows()
    except Exception:
        pass

    return results


def list_persons(*, service: Optional[FaceService] = None,
                 config=None,
                 log: Callable[[str], None] = print):
    """列出已注册的人（返回 PersonRow 列表）"""
    svc = _get_service(service, config)
    rows = svc.list_persons()
    if not rows:
        log("[列表] 空（还没有注册任何人）")
        return rows

    log("")
    log(f"{'ID':>4}  {'姓名':<16}  {'性别':<6}  {'年龄':<6}  {'样本':<6}  {'注册时间'}")
    log("-" * 80)
    for r in rows:
        g = {"M": "男", "F": "女"}.get(r.gender, "?")
        log(f"{r.id:>4}  {r.name:<16}  {g:<6}  {r.age:<6}  {r.num_samples:<6}  {r.created_at}")
    log(f"\n共 {len(rows)} 人")
    return rows


def delete_person(name: str, *,
                  service: Optional[FaceService] = None,
                  config=None,
                  log: Callable[[str], None] = print) -> bool:
    """删除一个人：返回 True 表示删到了东西"""
    svc = _get_service(service, config)
    if svc.delete(name):
        log(f"[删除成功] {name}")
        return True
    log(f"[未找到] {name}")
    return False
