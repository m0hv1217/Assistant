"""FaceService：注册 + 识别 + 人体检测 + 视觉状态感知 的统一入口"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import numpy as np

from cv.config import CVConfig, load_config
from cv.face.detector import FaceDetector, FaceResult
from cv.face.matcher import FaceMatcher, MatchResult
from cv.storage.db import FaceDB
from cv.storage.vectors import VectorStore


def _load_profile_store():
    """拿到「人物档案库」（项目根 profiles/store.py）。

    2026-12-04：CV 服务的实时识别原来只查自己的 `data/cv_data/persistent/faces.db`，
    那个库是 0 人（真人脸全都录在 `data/profiles/profiles.db` 里），所以
    「镜头里有个人」永远显示"未确认身份"。这里把档案库接进来当**第一优先**，
    老库留作兜底。

    CV 服务的工作目录是 `CV/`，默认 import 不到项目根的 profiles 包 —— 先把项目根
    塞进 sys.path。拿不到就返回 None（不影响别的功能）。
    """
    try:
        import sys

        root = Path(__file__).resolve().parents[3]      # CV/cv/face/service.py → 项目根
        if str(root) not in sys.path:
            sys.path.append(str(root))
        from profiles.store import get_profile_store

        return get_profile_store()
    except Exception as e:
        print(f"[FaceService] 人物档案库不可用（只查老库）: "
              f"{type(e).__name__}: {e}")
        return None


class FaceService:
    """CV 服务的核心业务对象。

    组装关系：
        FaceDetector  ← InsightFace（人脸检测 + 识别 + 性别年龄 + 活体）
        FaceDB        ← SQLite（persons 表）
        VectorStore   ← .npy（每人一个 (N, 512) 向量文件）
        FaceMatcher   ← 把所有向量拼成矩阵做余弦匹配
        YoloPersonDetector  ← YOLO 人体检测（默认关闭，动态启停）
        AsyncAffectWorker   ← py-feat 视觉状态（后台线程，惰性加载）

    生命周期：
        __init__      → 加载 detector + db + store + matcher，
                        可选加载 YOLO（取决于 cfg.yolo.enable），
                        可选启动 affect worker（取决于 cfg.affect.enable）
        reload()      → 从磁盘重新加载所有向量，重建匹配矩阵
        detect_all()  → 每帧调用：人脸 + 人体 + affect（异步）
    """

    def __init__(self, config: Optional[CVConfig] = None,
                 enable_yolo: Optional[bool] = None,
                 enable_affect: Optional[bool] = None):
        """
        参数：
            config:         配置对象；None 时用 load_config()
            enable_yolo:    是否加载 YOLO 人体检测
                            None → 跟随 cfg.yolo.enable
                            True/False → 强制开/关（忽略配置）
            enable_affect:  是否启动 affect worker
                            None → 跟随 cfg.affect.enable
                            True/False → 强制开/关
        """
        self.cfg = config or load_config()
        self.detector = FaceDetector(self.cfg)
        self.db = FaceDB(self.cfg.db_path)
        self.store = VectorStore(self.cfg.emb_dir)
        self.matcher = FaceMatcher(threshold=self.cfg.face.threshold)
        # 人物档案库（懒加载；拿不到就是 None，老库照用）
        self._profile_store = None
        self._profile_tried = False

        # ---------- YOLO 初始化 ----------
        # 批次 B 之后 yaml 里 yolo.enable=false，所以默认不加载。
        # 用户点 WebUI「启动 YOLO」→ /yolo/start → deps.enable_yolo_runtime()
        # → svc.enable_yolo() 动态加载。
        self.yolo = None
        want_yolo = enable_yolo if enable_yolo is not None else self.cfg.yolo.enable
        if want_yolo:
            try:
                from cv.person.yolo_detector import YoloPersonDetector
                self.yolo = YoloPersonDetector(self.cfg)
            except Exception as e:
                print(f"[FaceService] YOLO 初始化失败，跳过人体检测: {e}")
                self.yolo = None

        # ---------- Affect Worker 初始化 ----------
        self.affect_worker = None
        want_affect = enable_affect if enable_affect is not None else self.cfg.affect.enable
        if want_affect:
            self._init_affect_worker()

        self.reload()

    # ========================================================
    # Affect worker
    # ========================================================

    def _init_affect_worker(self):
        """初始化异步 affect worker（失败不影响其他功能）"""
        try:
            from cv.affect.extractor import AffectExtractor
            from cv.affect.async_worker import AsyncAffectWorker

            cfg_a = self.cfg.affect

            def factory():
                return AffectExtractor(
                    config=self.cfg,
                    device=cfg_a.device,
                    emotion_model=cfg_a.emotion_model,
                    use_resize=cfg_a.use_resize,
                    max_side=cfg_a.max_side,
                )

            # 生成一张纯黑图做预热（不依赖摄像头是否就绪）
            warmup_frame = np.zeros((480, 640, 3), dtype=np.uint8)

            self.affect_worker = AsyncAffectWorker(
                extractor_factory=factory,
                interval_sec=cfg_a.resolved_interval_sec(),
                warmup_frame=warmup_frame,
            )
            self.affect_worker.start()
            print("[FaceService] affect worker 已启动（后台加载模型）")
        except Exception as e:
            print(f"[FaceService] affect worker 初始化失败: "
                  f"{type(e).__name__}: {e}")
            self.affect_worker = None

    def wait_affect_ready(self, timeout: float = 60.0) -> bool:
        """等待 affect 模型加载完成（可在 lifespan 里调用）"""
        if self.affect_worker is None:
            return False
        return self.affect_worker.wait_ready(timeout=timeout)

    def stop_affect(self):
        """停止 affect worker"""
        if self.affect_worker is not None:
            self.affect_worker.stop()

    # ========================================================
    # 人脸库
    # ========================================================

    def reload(self):
        """重新从磁盘加载所有向量，重建匹配矩阵。

        优化：DB 只查一次，同时收集 meta 与 by_name。
        原实现两次调用 list_all() 属于重复 IO。
        """
        rows = self.db.list_all()

        meta: dict[str, tuple[str, int]] = {}
        by_name: dict[str, np.ndarray] = {}

        for row in rows:
            meta[row.name] = (row.gender, row.age)
            p = Path(row.emb_path)
            if p.exists():
                try:
                    by_name[row.name] = np.load(p)
                except Exception as e:
                    print(f"[FaceService] 加载 {row.name} 向量失败: "
                          f"{type(e).__name__}: {e}")

        self.matcher.build(by_name, meta)
        print(f"[FaceService] 已加载 {len(by_name)} 人，"
              f"{self.matcher.num_vectors} 个向量")

    # ========================================================
    # 主检测接口
    # ========================================================

    def _match_profile(self, emb: np.ndarray,
                       min_sim: float = 0.50) -> Optional[MatchResult]:
        """拿这张脸去「人物档案库」里认人（老库认不出时的第二道）。

        命中返回 MatchResult（is_known=True），没命中或档案库不可用返回 None。
        阈值 0.50：同图自比 1.000、不同人 0.044，留足余量。
        """
        if not self._profile_tried:
            self._profile_tried = True
            self._profile_store = _load_profile_store()
            n = 0
            try:
                n = len(self._profile_store.list_profiles()) if self._profile_store else 0
            except Exception:
                n = 0
            if self._profile_store is not None:
                print(f"[FaceService] 人物档案库已接入（{n} 人）")
        if self._profile_store is None:
            return None
        try:
            hit = self._profile_store.match_face(emb, min_sim=min_sim)
        except Exception as e:
            print(f"[FaceService] 档案库比对失败: {type(e).__name__}: {e}")
            return None
        if not hit.get("person_id"):
            return None
        return MatchResult(
            name=str(hit.get("name") or ""),
            similarity=float(hit.get("sim") or 0.0),
            is_known=True,
            gender=None,
            age=None,
        )

    def detect_all(self, image: np.ndarray, frame_id: int = 0) -> dict:
        """
        同时检测人脸 + 人体 + 视觉状态，返回完整结果。

        返回结构：
            {
              "faces":   [{bbox, name, similarity, is_known, gender, age,
                           is_live, liveness_score, det_score}, ...],
              "persons": [{bbox, confidence, person_id}, ...],
              "affect":  { 精简模式 AffectState dict，或 None },
              "affect_age_sec": float 或 None,
            }

        注意：
            - persons 恒为 list（YOLO 未启用时为空列表，不会为 None）
            - affect 可能为 None（worker 未就绪 / 距上次推理 > 10s）
        """
        # ---- 人脸 ----
        faces_raw = self.detector.detect(image)
        faces = []
        for f in faces_raw:
            m = self.matcher.match(f.embedding)
            # 老库（faces.db）认不出时，再问「人物档案库」——真人脸都录在那儿
            if not m.is_known:
                m2 = self._match_profile(f.embedding)
                if m2 is not None:
                    m = m2
            faces.append({
                "bbox": f.bbox,
                "name": m.name,
                "similarity": m.similarity,
                "is_known": m.is_known,
                "gender": f.gender,
                "age": f.age,
                "is_live": f.is_live,
                "liveness_score": f.liveness_score,
                "det_score": f.det_score,
            })

        # ---- 人体 ----
        persons = []
        if self.yolo is not None:
            try:
                boxes = self.yolo.detect(image)
                persons = [
                    {"bbox": p.bbox, "confidence": p.confidence,
                     "person_id": p.person_id}
                    for p in boxes
                ]
            except Exception as e:
                print(f"[FaceService] YOLO 检测失败: {e}")

        # ---- 视觉状态（异步提交 + 取最新结果）----
        affect_dict = None
        affect_age = None

        if self.affect_worker is not None and faces:
            # 取最大人脸的信息作为上下文
            biggest = max(faces, key=lambda f: (
                (f["bbox"][2] - f["bbox"][0]) *
                (f["bbox"][3] - f["bbox"][1])
            ))
            # 异步提交给 affect worker（非阻塞）
            self.affect_worker.submit(
                image,
                bbox=biggest["bbox"],
                person_name=biggest["name"],
                frame_id=frame_id,
            )

            # 取最新结果
            v = self.affect_worker.latest()
            if v is not None and not v.is_empty():
                # 计算缓存年龄
                age = time.time() - v.timestamp if v.timestamp > 0 else -1.0
                # 双重过滤：只推送 0-10 秒内的新鲜值
                if 0.0 <= age <= 10.0:
                    affect_dict = v.to_dict(include_au=False)
                    affect_age = round(age, 2)

        return {
            "faces": faces,
            "persons": persons,
            "affect": affect_dict,
            "affect_age_sec": affect_age,
        }

    # ========================================================
    # 注册 / 识别 / 管理
    # ========================================================

    def register(self, name: str, image: np.ndarray) -> dict:
        """注册一个人（从 BGR 图像）。

        同名重复调用会**追加**样本（不覆盖），多角度注册可提高识别率。
        """
        faces = self.detector.detect(image)
        if not faces:
            return {"ok": False, "message": "未检测到人脸"}
        face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))

        emb_path, count = self.store.append(name, face.embedding)
        self.db.upsert(name, face.gender, face.age, str(emb_path), count)
        self.reload()

        return {
            "ok": True,
            "name": name,
            "gender": face.gender,
            "age": face.age,
            "num_samples": count,
            "det_score": face.det_score,
        }

    def recognize(self, image: np.ndarray) -> list[dict]:
        """识别一张图里的所有人脸（同步接口，供 /recognize 使用）"""
        faces = self.detector.detect(image)
        results = []
        for f in faces:
            m = self.matcher.match(f.embedding)
            results.append({
                "bbox": f.bbox,
                "name": m.name,
                "similarity": m.similarity,
                "is_known": m.is_known,
                "gender": f.gender,
                "age": f.age,
                "is_live": f.is_live,
                "liveness_score": f.liveness_score,
                "det_score": f.det_score,
            })
        return results

    def list_persons(self):
        """列出人脸库中所有人员（PersonRow 列表）"""
        return self.db.list_all()

    def delete(self, name: str) -> bool:
        """删除一个人：DB 记录 + 向量文件 + 重建匹配矩阵。

        返回 True 表示至少有一步删除成功（避免因一侧残留而报失败）。
        """
        ok_db = self.db.delete(name)
        ok_file = self.store.delete(name)
        self.reload()
        return ok_db or ok_file

    # ========================================================
    # YOLO 动态启停
    # ========================================================

    def enable_yolo(self) -> bool:
        """动态启用 YOLO 人体检测（首次调用时加载模型）。

        幂等：已加载直接返回 True。
        由 deps.enable_yolo_runtime() 在用户点「启动 YOLO」时调用。
        """
        if self.yolo is not None:
            return True
        try:
            from cv.person.yolo_detector import YoloPersonDetector
            self.yolo = YoloPersonDetector(self.cfg)
            print("[FaceService] YOLO 人体检测已启用")
            return True
        except Exception as e:
            print(f"[FaceService] YOLO 启用失败: "
                  f"{type(e).__name__}: {e}")
            return False

    def disable_yolo(self):
        """动态禁用 YOLO 人体检测（释放模型引用，交 GC 回收）"""
        self.yolo = None
        print("[FaceService] YOLO 人体检测已禁用")