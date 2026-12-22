"""全局配置加载（含工作模型覆盖）"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml


CV_ROOT = Path(__file__).resolve().parent.parent
ASSISTANT_ROOT = CV_ROOT.parent

# 统一目录约定（2026-10-22 起）：config/ 放配置，data/ 放数据
CONFIG_DIR = ASSISTANT_ROOT / "config"
DATA_DIR = ASSISTANT_ROOT / "data"
CV_DATA_DIR = DATA_DIR / "cv_data"

# 工作模型表路径（由 model_manager.py 维护，在 Assistant/config/ 下）
ACTIVE_MODELS_PATH = CONFIG_DIR / "active_models.json"


# ============================================================
# 各段配置
# ============================================================

@dataclass
class FaceConfig:
    model: str = "buffalo_l"
    threshold: float = 0.55
    det_size: tuple = (640, 640)
    use_gpu: bool = False


@dataclass
class LivenessConfig:
    enable: bool = True
    mode: str = "normal"
    threshold: float = 0.8


@dataclass
class YoloConfig:
    enable: bool = True
    model: str = "yolo11n.pt"
    device: str = "cpu"
    conf: float = 0.5
    classes: list = field(default_factory=lambda: [0])

@dataclass
class PoseConfig:
    """姿态检测（YOLO-pose）配置"""
    enable: bool = True
    model: str = "yolo26m-pose.pt"
    device: str = "cpu"
    conf: float = 0.5
    # 后台刷新间隔（秒）—— 1 Hz 足够
    interval_sec: float = 1.0


@dataclass
class ObjectConfig:
    """物体检测（YOLO，80 类 COCO）配置"""
    enable: bool = True
    model: str = "yolo11n.pt"       # 复用现有的
    device: str = "cpu"
    conf: float = 0.4
    interval_sec: float = 1.0
    # COCO 中文名（可选，用于显示）
    max_objects: int = 20

@dataclass
class StorageConfig:
    # 绝对路径：持久数据库 + 缓存（截图/临时帧）
    db_path: str = str(CV_DATA_DIR / "persistent" / "faces.db")
    emb_dir: str = str(CV_DATA_DIR / "persistent" / "embeddings")
    snapshot_dir: str = str(CV_DATA_DIR / "cache" / "snapshots")


@dataclass
class ApiConfig:
    host: str = "127.0.0.1"
    port: int = 8100


@dataclass
class PathsConfig:
    insightface_root: str = "models/insightface"
    yolo_dir: str = "models/yolo"
    liveness_dir: str = "models/liveness"


@dataclass
class AffectConfig:
    """视觉状态感知（py-feat）配置"""
    enable: bool = True
    device: str = "cpu"
    emotion_model: str = "svm"
    use_resize: bool = True
    max_side: int = 480
    interval_sec: float = 1.5

    # ---- 采样档位（2026-10-22）----
    # interval_profile: 高(1.2s) / 中(3.0s, 默认) / 低(5.0s) / 自定义(custom_interval_sec)
    interval_profile: str = "中"
    custom_interval_sec: float = 3.0

    # 等待 affect 就绪的最长秒数（CPU 版 py-feat 首次加载可达 60-120s）
    ready_timeout_sec: float = 180.0

    def resolved_interval_sec(self) -> float:
        """把档位解析成秒数；档位非法时退回 interval_sec（兼容旧配置）。"""
        presets = {"高": 1.2, "中": 3.0, "低": 5.0}
        profile = (self.interval_profile or "").strip()
        if profile in presets:
            return presets[profile]
        if profile.lower() in ("自定义", "custom"):
            try:
                return max(0.5, min(30.0, float(self.custom_interval_sec)))
            except (TypeError, ValueError):
                return 3.0
        try:
            return max(0.5, min(30.0, float(self.interval_sec)))
        except (TypeError, ValueError):
            return 1.5


# ============================================================
# 工作模型读取
# ============================================================

def _load_active_models() -> dict:
    """
    读取 active_models.json 的 active 部分。

    结构示例：
        {
          "version": "1.0",
          "updated_at": "...",
          "active": {
            "CV.face":  {"name": "buffalo_l", "rel_path": "...", ...},
            "CV.yolo":  {"name": "yolo11n.pt", "rel_path": "...", ...},
            ...
          }
        }

    文件不存在 / 损坏 → 返回 {}
    """
    if not ACTIVE_MODELS_PATH.exists():
        return {}
    try:
        data = json.loads(ACTIVE_MODELS_PATH.read_text(encoding="utf-8"))
        return data.get("active", {}) or {}
    except Exception as e:
        print(f"[Config] 读取 active_models.json 失败: {e}，沿用默认")
        return {}


# ============================================================
# 顶层配置
# ============================================================

@dataclass
class CVConfig:
    face: FaceConfig = field(default_factory=FaceConfig)
    liveness: LivenessConfig = field(default_factory=LivenessConfig)
    yolo: YoloConfig = field(default_factory=YoloConfig)
    pose: PoseConfig = field(default_factory=PoseConfig)
    objects: ObjectConfig = field(default_factory=ObjectConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    affect: AffectConfig = field(default_factory=AffectConfig)

    # ========================================================
    # 工作模型覆盖（优先于内嵌默认）
    # ========================================================

    def __post_init__(self):
        """
        读取 Assistant/data/active_models.json 覆盖默认值。

        三重保障：
            1. 文件不存在 → 直接用默认
            2. role 未设置 → 该字段用默认
            3. 模型文件不存在 → 警告 + 用默认
        """
        active = _load_active_models()
        if not active:
            return

        # ---- CV.face（人脸识别模型：目录名）----
        entry = active.get("CV.face")
        if entry:
            name = entry.get("name", "")
            # 只接受已知目录名（避免路径歧义）
            if name in ("buffalo_l", "antelopev2"):
                if name != self.face.model:
                    print(f"[Config] CV.face → {name} (原: {self.face.model})")
                self.face.model = name
            else:
                print(f"[Config] active_models 里 CV.face={name!r} 不支持，"
                      f"沿用默认 {self.face.model}")

        # ---- CV.yolo（YOLO 模型：文件名）----
        entry = active.get("CV.yolo")
        if entry:
            name = entry.get("name", "")
            yolo_path = CV_ROOT / "models" / "yolo" / name
            if name and yolo_path.exists():
                if name != self.yolo.model:
                    print(f"[Config] CV.yolo → {name} (原: {self.yolo.model})")
                self.yolo.model = name
            else:
                print(f"[Config] active_models 里 CV.yolo={name!r} 不存在"
                      f"（{yolo_path}），沿用默认 {self.yolo.model}")

    # ---- 路径解析 ----
    def _abs(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else (CV_ROOT / p)

    @property
    def insightface_root(self) -> Path:
        return self._abs(self.paths.insightface_root)

    @property
    def yolo_dir(self) -> Path:
        return self._abs(self.paths.yolo_dir)

    @property
    def liveness_dir(self) -> Path:
        return self._abs(self.paths.liveness_dir)

    @property
    def db_path(self) -> Path:
        return self._abs(self.storage.db_path)

    @property
    def emb_dir(self) -> Path:
        return self._abs(self.storage.emb_dir)

    @property
    def snapshot_dir(self) -> Path:
        return self._abs(self.storage.snapshot_dir)

    # ---- 目录布局整理 ----
    def ensure_models_layout(self, model_name: Optional[str] = None) -> Path:
        model_name = model_name or self.face.model
        root = self.insightface_root
        expected = root / "models" / model_name
        legacy = root / model_name

        if expected.exists():
            return expected

        if legacy.exists():
            print(f"[config] 检测到模型在旧位置: {legacy}")
            print(f"[config] 自动移动到: {expected}")
            expected.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy), str(expected))
            return expected

        return expected


# ============================================================
# 构建
# ============================================================

def _build(cls, data):
    """用 dict 填充 dataclass（忽略未知字段）"""
    if not data:
        return cls()
    fields = {f.name for f in cls.__dataclass_fields__.values()}
    kwargs = {k: v for k, v in data.items() if k in fields}
    if cls is FaceConfig and "det_size" in kwargs and isinstance(kwargs["det_size"], list):
        kwargs["det_size"] = tuple(kwargs["det_size"])
    return cls(**kwargs)


def load_config(path=None) -> CVConfig:
    """加载 YAML 配置；找不到则返回默认配置

    注意：CVConfig 构造完成后，__post_init__ 会读取 active_models.json
    覆盖 face.model / yolo.model。
    """
    if path is None:
        path = CONFIG_DIR / "cv.yaml"
    path = Path(path)
    if not path.exists():
        return CVConfig()
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    return CVConfig(
        face=_build(FaceConfig, raw.get("face")),
        liveness=_build(LivenessConfig, raw.get("liveness")),
        yolo=_build(YoloConfig, raw.get("yolo")),
        pose=_build(PoseConfig, raw.get("pose")),
        objects=_build(ObjectConfig, raw.get("objects")),
        storage=_build(StorageConfig, raw.get("storage")),
        api=_build(ApiConfig, raw.get("api")),
        paths=_build(PathsConfig, raw.get("paths")),
        affect=_build(AffectConfig, raw.get("affect")),
    )