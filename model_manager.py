#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
model_manager.py —— 家庭助手模型管理器（含工作模型管理）

新增功能：
    - active                显示当前工作模型
    - use <role> <model>    切换某角色的工作模型
    - snapshot [name]       保存当前工作模型为快照
    - snapshots             列出所有快照
    - snapshot-info <name>  查看快照详情
    - snapshot-delete <n>   删除快照
    - load <name>           从快照恢复
    - reset                 恢复出厂默认
    - export <file> [snap]  导出快照到文件
    - import <file> [name]  从文件导入快照
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional

# 本地模块（同目录）
try:
    import env_check
except ImportError:
    env_check = None

# ============================================================
# 路径配置
# ============================================================

ROOT = Path(__file__).resolve().parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
REGISTRY_FILE = CONFIG_DIR / "model_registry.json"
BACKUP_DIR = DATA_DIR / "model_backups"
ACTIVE_FILE = CONFIG_DIR / "active_models.json"
SNAPSHOT_DIR = CONFIG_DIR / "model_snapshots"

SCAN_ROOTS = {
    "CV": ROOT / "CV" / "models",
    "ASR": ROOT / "ASR" / "models",
}

MODEL_EXTS = {
    ".onnx", ".pt", ".pth", ".gguf",
    ".bin", ".safetensors", ".ckpt",
    ".h5", ".pb", ".tflite",
}

SKIP_DIRS = {
    "__pycache__", ".git", ".idea", ".vscode",
    "logs", "data", "tmp",
}

COMPONENT_PATTERNS = [
    re.compile(r"^(encoder|decoder|joiner)\.(int8\.)?onnx$", re.I),
    re.compile(r"^model(\.int8)?\.onnx$", re.I),
    re.compile(r"^am\.mvn$", re.I),
    re.compile(r"^tokens\.txt$", re.I),
    re.compile(r"^(1k3d68|2d106det|det_10g|genderage|scrfd_10g_bnkps|"
               r"w600k_r50|glintr100)\.onnx$", re.I),
]

STANDALONE_PATTERNS = [
    re.compile(r"^yolo\d+[a-z]*[\w\-]*\.pt$", re.I),
    re.compile(r"^yolov\d+[\w\-]*\.pt$", re.I),
    re.compile(r"^liveness\.onnx$", re.I),
    re.compile(r".*campplus.*\.onnx$", re.I),
    re.compile(r".*eres2net.*\.onnx$", re.I),
    re.compile(r".*3dspeaker.*\.onnx$", re.I),
    re.compile(r"^resnet18.*\.pth$", re.I),
    re.compile(r"^.*\.gguf$", re.I),
]


# ============================================================
# 角色定义（工作模型）
# ============================================================

# role_key → (module, 期望的模型类型, 中文描述)
ROLES: dict[str, tuple[str, str, str]] = {
    "CV.face":        ("CV",  "face_recognition",  "CV 人脸识别"),
    "CV.yolo":        ("CV",  "yolo_det",          "CV 人体检测"),
    "ASR.stream_asr": ("ASR", "stream_asr",        "ASR 流式识别"),
    "ASR.audio_ser":  ("ASR", "offline_asr_ser",   "ASR 情绪识别"),
    "ASR.speaker":    ("ASR", "speaker",           "ASR 声纹识别"),
}

# 出厂默认工作模型
DEFAULT_ACTIVE: dict[str, str] = {
    "CV.face":        "buffalo_l",
    "CV.yolo":        "yolo11n.pt",
    "ASR.stream_asr": "sherpa-onnx-streaming-paraformer-bilingual-zh-en",
    "ASR.audio_ser":  "sensevoice",
    "ASR.speaker":    "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
}

DEFAULT_SNAPSHOT_NAME = "default"


# ============================================================
# 描述库（已知模型）
# ============================================================

DESCRIPTIONS = {
    "buffalo_l":
        "InsightFace 官方人脸识别套件（5 件套）。识别精度高，通用性好。",
    "antelopev2":
        "InsightFace 新一代人脸识别套件。精度比 buffalo_l 略高，速度略慢。",
    "liveness":
        "人脸活体检测模型（MiniFASNet）。区分真人与照片/视频翻拍。",
    "yolo11n":
        "YOLO11 nano。CPU 上 30+ FPS，适合实时人体检测。",
    "yolo26m":
        "YOLO26 medium，多任务（检测/分割/姿态/分类）。精度高但慢。",
    "yolo26n":
        "YOLO26 nano，多任务轻量版。速度快，精度适中。",
    "yolov8l-worldv2":
        "YOLOv8 Large World v2，开放词汇检测。支持文本提示自定义类别。",
    "yolov8m":
        "YOLOv8 medium，通用检测中等模型。平衡速度和精度。",
    "yolov8n":
        "YOLOv8 nano，通用检测轻量模型。速度优先。",
    "resnet18-f37072fd":
        "ResNet18 ImageNet 预训练权重。py-feat 依赖，勿删除。",
    "nemotron-560ms":
        "NVIDIA Nemotron 3.5 ASR Streaming 0.6B INT8（英文专用版）。",
    "nemotron-160ms":
        "Nemotron 3.5 ASR Streaming 0.6B INT8（英文专用版，低延迟）。",
    "nemotron-3.5-560ms":
        "NVIDIA Nemotron 3.5 ASR Streaming 0.6B（多语言版），40+ 语言。",
    "nemotron-3.5-320ms":
        "Nemotron 3.5 ASR Streaming 多语言版（320ms 低延迟）。",
    "sensevoice":
        "FunAudioLLM SenseVoice Small（中/英/日/韩/粤）。"
        "离线识别 + 情感识别 + 音频事件检测。INT8 量化。",
    "sherpa-onnx-streaming-paraformer-bilingual-zh-en":
        "Paraformer 流式 ASR（中英双语）。中文精度高，实时性好。",
    "sherpa-onnx-streaming-paraformer-zh":
        "Paraformer 流式 ASR（中文专用，旧版）。",
    "sherpa-onnx-paraformer-zh":
        "Paraformer 离线 ASR（中文专用）。需要整段音频，精度高。",
    "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced":
        "3D-Speaker CAM++ 声纹识别（中英双语 advanced）。192 维。",
    "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k":
        "3D-Speaker ERes2Net 声纹识别（中文 base）。精度更高，稍慢。",
    "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common":
        "3D-Speaker ERes2Net v2 声纹识别（中文）。",
}


# ============================================================
# 工具函数
# ============================================================

def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ["KB", "MB", "GB", "TB"]:
        n /= 1024
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n:.1f} PB"


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _file_fingerprint(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return "ql-error"
    h = hashlib.sha1()
    try:
        with open(path, "rb") as fp:
            h.update(fp.read(1024 * 1024))
            if size > 2 * 1024 * 1024:
                fp.seek(-1024 * 1024, 2)
                h.update(fp.read(1024 * 1024))
    except OSError:
        return "ql-error"
    return f"ql-{size}-{h.hexdigest()[:12]}"


def _dir_fingerprint(path: Path) -> str:
    try:
        files = sorted([f for f in path.rglob("*") if f.is_file()])
    except OSError:
        return "ql-error"
    h = hashlib.sha1()
    total = 0
    for f in files:
        try:
            st = f.stat()
            total += st.st_size
            h.update(f.name.encode("utf-8"))
            h.update(str(st.st_size).encode("utf-8"))
        except OSError:
            continue
    return f"ql-{len(files)}f-{total}-{h.hexdigest()[:12]}"


def quick_fingerprint(path: Path) -> str:
    return _file_fingerprint(path) if path.is_file() else _dir_fingerprint(path)


def full_sha256(path: Path) -> str:
    h = hashlib.sha256()
    if path.is_file():
        try:
            with open(path, "rb") as fp:
                for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                    h.update(chunk)
        except OSError:
            return "sha-error"
    else:
        files = sorted([f for f in path.rglob("*") if f.is_file()])
        for f in files:
            h.update(f.name.encode("utf-8"))
            try:
                with open(f, "rb") as fp:
                    for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                        h.update(chunk)
            except OSError:
                continue
    return h.hexdigest()


def dir_size(path: Path) -> tuple[int, int]:
    if path.is_file():
        try:
            return path.stat().st_size, 1
        except OSError:
            return 0, 0
    total, count = 0, 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
                count += 1
            except OSError:
                continue
    return total, count


# ============================================================
# 分类
# ============================================================

def classify(rel_path: str, name: str, module: str) -> tuple[str, str]:
    n = name.lower()
    p = rel_path.lower().replace("\\", "/")

    if module == "CV":
        if "insightface/models/" in p:
            if "buffalo" in n:
                return "face_recognition", "人脸检测+识别+性别年龄（buffalo_l）"
            if "antelope" in n:
                return "face_recognition", "人脸检测+识别（antelopev2）"
            return "face_recognition", "人脸识别套件"
        if "insightface/addons" in p or "liveness" in n:
            return "liveness", "人脸活体检测"
        if "yolo" in n:
            if "pose" in n:
                return "yolo_pose", "YOLO 姿态估计"
            if "seg" in n:
                return "yolo_seg", "YOLO 实例分割"
            if "cls" in n:
                return "yolo_cls", "YOLO 图像分类"
            if "world" in n:
                return "yolo_world", "YOLO 开放词汇检测"
            return "yolo_det", "YOLO 通用检测"
        if "resnet18" in n:
            return "backbone", "ResNet18 骨干（py-feat 依赖）"
        return "cv_other", "视觉模型"

    if module == "ASR":
        if "nemotron" in n:
            if "3.5" in n or "3-5" in n:
                return "stream_asr", "流式 ASR（Nemotron 3.5 多语言）"
            return "stream_asr", "流式 ASR（Nemotron 英文）"
        if "sensevoice" in n:
            return "offline_asr_ser", "离线 ASR + 情感 + 事件"
        if "paraformer" in n:
            if "streaming" in n:
                return "stream_asr", "流式 ASR（Paraformer）"
            return "offline_asr", "离线 ASR（Paraformer）"
        if any(x in n for x in ["campplus", "eres2net", "3dspeaker"]):
            return "speaker", "声纹识别（说话人验证）"
        return "asr_other", "语音模型"

    return "unknown", "未知"


def get_description(name: str, model_type: str) -> str:
    if name in DESCRIPTIONS:
        return DESCRIPTIONS[name]
    for k, v in DESCRIPTIONS.items():
        if k.lower() in name.lower() or name.lower() in k.lower():
            return v
    templates = {
        "face_recognition": "人脸识别套件。",
        "liveness": "人脸活体检测模型。",
        "yolo_det": "YOLO 系列通用目标检测模型。",
        "yolo_pose": "YOLO 姿态估计模型（人体关键点）。",
        "yolo_seg": "YOLO 实例分割模型。",
        "yolo_cls": "YOLO 图像分类模型。",
        "yolo_world": "YOLO 开放词汇检测模型。",
        "backbone": "神经网络骨干模型。",
        "stream_asr": "流式语音识别模型。",
        "offline_asr": "离线语音识别模型。",
        "offline_asr_ser": "离线 ASR + 情感 + 事件识别。",
        "speaker": "声纹识别（说话人验证）模型。",
    }
    return templates.get(model_type, "（待补充描述）")


# ============================================================
# 数据模型
# ============================================================

@dataclass
class Model:
    key: str
    name: str
    module: str
    type: str
    function: str
    rel_path: str
    abs_path: str
    is_dir: bool
    size_bytes: int
    file_count: int
    fingerprint: str
    sha256_full: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    added_at: str = ""
    last_seen: str = ""
    note: str = ""

    @property
    def size_human(self) -> str:
        return human_size(self.size_bytes)


# ============================================================
# 模型数据库
# ============================================================

class ModelDB:

    def __init__(self, json_path: Path = REGISTRY_FILE):
        self.json_path = Path(json_path)
        self.version = "1.0"
        self.last_scan = ""
        self.models: dict[str, Model] = {}

    def load(self) -> bool:
        if not self.json_path.exists():
            return False
        try:
            data = json.loads(self.json_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"{_ts()} [DB] 读取失败: {e}")
            return False

        self.version = data.get("version", "1.0")
        self.last_scan = data.get("last_scan", "")
        self.models = {}
        for k, v in (data.get("models") or {}).items():
            try:
                valid = {f.name for f in Model.__dataclass_fields__.values()}
                kwargs = {kk: vv for kk, vv in v.items() if kk in valid}
                self.models[k] = Model(**kwargs)
            except Exception as e:
                print(f"{_ts()} [DB] 跳过损坏记录 {k}: {e}")
        return True

    def save(self):
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "version": self.version,
            "last_scan": self.last_scan,
            "models": {k: asdict(m) for k, m in self.models.items()},
        }
        tmp = self.json_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.json_path)

    def get(self, name_or_key: str) -> Optional[Model]:
        if name_or_key in self.models:
            return self.models[name_or_key]
        for m in self.models.values():
            if m.name == name_or_key:
                return m
        for m in self.models.values():
            if name_or_key.lower() in m.name.lower():
                return m
        return None

    def get_all(self, name_or_key: str) -> list[Model]:
        out = []
        if name_or_key in self.models:
            return [self.models[name_or_key]]
        for m in self.models.values():
            if m.name == name_or_key:
                out.append(m)
        if out:
            return out
        for m in self.models.values():
            if name_or_key.lower() in m.name.lower():
                out.append(m)
        return out

    def find_by_type(self, module: str, model_type: str) -> list[Model]:
        return [m for m in self.models.values()
                if m.module == module and m.type == model_type]

    def upsert(self, model: Model):
        self.models[model.key] = model

    def remove(self, key: str) -> bool:
        if key in self.models:
            del self.models[key]
            return True
        return False


# ============================================================
# 工作模型（active_models.json）
# ============================================================

class ActiveModels:
    """管理工作模型表"""

    def __init__(self, path: Path = ACTIVE_FILE):
        self.path = Path(path)
        self.version = "1.0"
        self.updated_at = ""
        # {role: {"name": ..., "rel_path": ..., "module": ..., "type": ...}}
        self.active: dict[str, dict] = {}

    def load(self) -> bool:
        if not self.path.exists():
            return False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"{_ts()} [Active] 读取失败: {e}")
            return False
        self.version = data.get("version", "1.0")
        self.updated_at = data.get("updated_at", "")
        self.active = data.get("active", {}) or {}
        return True

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = now_str()
        data = {
            "version": self.version,
            "updated_at": self.updated_at,
            "active": self.active,
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def get(self, role: str) -> Optional[dict]:
        return self.active.get(role)

    def set(self, role: str, model: Model):
        """用 Model 记录设置角色"""
        self.active[role] = {
            "name": model.name,
            "rel_path": model.rel_path,
            "module": model.module,
            "type": model.type,
        }

    def set_by_name(self, role: str, name: str):
        """只设名字（用于恢复默认时 registry 里还没有的模型）"""
        self.active[role] = {
            "name": name,
            "rel_path": "",
            "module": ROLES.get(role, ("?",))[0],
            "type": ROLES.get(role, ("?", "?", "?"))[1],
        }

    def remove(self, role: str) -> bool:
        if role in self.active:
            del self.active[role]
            return True
        return False

    def to_snapshot_dict(self) -> dict:
        return {
            "version": self.version,
            "saved_at": now_str(),
            "active": dict(self.active),
        }

    def load_from_snapshot(self, snapshot: dict):
        self.active = dict(snapshot.get("active", {}))


# ============================================================
# 快照管理
# ============================================================

class Snapshots:
    """管理快照目录"""

    def __init__(self, path: Path = SNAPSHOT_DIR):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)

    def _file(self, name: str) -> Path:
        return self.path / f"{name}.json"

    def exists(self, name: str) -> bool:
        return self._file(name).exists()

    def save(self, name: str, active: ActiveModels,
             meta: Optional[dict] = None) -> Path:
        p = self._file(name)
        data = active.to_snapshot_dict()
        data["name"] = name
        if meta:
            data["meta"] = meta
        p.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return p

    def load(self, name: str) -> Optional[dict]:
        p = self._file(name)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  [错误] 读取快照失败: {e}")
            return None

    def list(self) -> list[dict]:
        out = []
        for f in sorted(self.path.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                out.append({
                    "name": f.stem,
                    "saved_at": data.get("saved_at", "?"),
                    "active": data.get("active", {}),
                    "meta": data.get("meta", {}),
                })
            except Exception:
                continue
        out.sort(key=lambda x: x["saved_at"], reverse=True)
        return out

    def delete(self, name: str) -> bool:
        p = self._file(name)
        if p.exists():
            p.unlink()
            return True
        return False

    def export_to(self, name: str, dest: Path) -> bool:
        """复制快照到外部文件"""
        src = self._file(name)
        if not src.exists():
            return False
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            return True
        except Exception as e:
            print(f"  [错误] 导出失败: {e}")
            return False

    def import_from(self, src: Path, name: Optional[str] = None) -> Optional[str]:
        """从外部文件导入，返回最终快照名"""
        if not src.exists():
            print(f"  [错误] 文件不存在: {src}")
            return None
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  [错误] 解析失败: {e}")
            return None

        if "active" not in data:
            print(f"  [错误] 不是有效的快照文件（缺 'active'）")
            return None

        final_name = name or src.stem
        if self.exists(final_name):
            print(f"  [警告] 快照 '{final_name}' 已存在，覆盖")
        self._file(final_name).write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return final_name


# ============================================================
# 扫描器（不变）
# ============================================================

class Scanner:

    def __init__(self, root: Path):
        self.root = root

    def scan_all(self) -> list[Model]:
        results: list[Model] = []
        for module, scan_root in SCAN_ROOTS.items():
            if not scan_root.exists():
                continue
            results.extend(self._scan_module(module, scan_root))
        return results

    def _scan_module(self, module: str, scan_root: Path) -> list[Model]:
        model_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(scan_root):
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith(".")
            ]
            for fn in filenames:
                p = Path(dirpath) / fn
                if p.suffix.lower() in MODEL_EXTS:
                    model_files.append(p)

        dir_models: dict[Path, list[Path]] = {}
        standalone: list[Path] = []

        for f in model_files:
            fn = f.name
            if self._is_component(fn):
                dir_models.setdefault(f.parent, []).append(f)
            else:
                standalone.append(f)

        models: list[Model] = []
        for parent in dir_models:
            m = self._make_dir_model(module, parent)
            if m:
                models.append(m)
        for f in standalone:
            m = self._make_file_model(module, f)
            if m:
                models.append(m)
        return models

    @staticmethod
    def _is_component(fn: str) -> bool:
        return any(p.match(fn) for p in COMPONENT_PATTERNS)

    def _make_dir_model(self, module: str, parent: Path) -> Optional[Model]:
        if not parent.exists():
            return None
        rel = parent.relative_to(ROOT).as_posix()
        size, count = dir_size(parent)
        if size == 0:
            return None
        name = parent.name
        mtype, function = classify(rel, name, module)
        key = f"{module}::{rel}"
        return Model(
            key=key, name=name, module=module, type=mtype, function=function,
            rel_path=rel, abs_path=str(parent), is_dir=True,
            size_bytes=size, file_count=count,
            fingerprint=quick_fingerprint(parent),
            description=get_description(name, mtype),
            added_at=now_str(), last_seen=now_str(),
        )

    def _make_file_model(self, module: str, f: Path) -> Optional[Model]:
        if not f.exists():
            return None
        rel = f.relative_to(ROOT).as_posix()
        size, _ = dir_size(f)
        name = f.name
        mtype, function = classify(rel, name, module)
        key = f"{module}::{rel}"
        return Model(
            key=key, name=name, module=module, type=mtype, function=function,
            rel_path=rel, abs_path=str(f), is_dir=False,
            size_bytes=size, file_count=1,
            fingerprint=quick_fingerprint(f),
            description=get_description(name, mtype),
            added_at=now_str(), last_seen=now_str(),
        )


def merge_scan(db: ModelDB, scanned: list[Model]) -> dict:
    report = {"added": 0, "updated": 0, "removed": 0}
    scanned_by_key = {m.key: m for m in scanned}
    existing_keys = set(db.models.keys())
    scanned_keys = set(scanned_by_key.keys())

    for key, new_m in scanned_by_key.items():
        if key in db.models:
            old = db.models[key]
            new_m.tags = old.tags
            new_m.sha256_full = old.sha256_full
            new_m.note = old.note
            new_m.added_at = old.added_at or new_m.added_at
            db.models[key] = new_m
            report["updated"] += 1
        else:
            db.models[key] = new_m
            report["added"] += 1

    for key in existing_keys - scanned_keys:
        db.remove(key)
        report["removed"] += 1

    db.last_scan = now_str()
    return report


# ============================================================
# 输出格式
# ============================================================

TYPE_CN = {
    "face_recognition": "人脸识别",
    "liveness": "活体检测",
    "yolo_det": "YOLO检测",
    "yolo_pose": "YOLO姿态",
    "yolo_seg": "YOLO分割",
    "yolo_cls": "YOLO分类",
    "yolo_world": "YOLO开放检测",
    "backbone": "骨干网络",
    "cv_other": "视觉其他",
    "stream_asr": "流式ASR",
    "offline_asr": "离线ASR",
    "offline_asr_ser": "ASR+情感",
    "speaker": "声纹",
    "asr_other": "语音其他",
    "unknown": "未知",
}


def print_table(models: list[Model]):
    if not models:
        print("  (无模型)")
        return
    models = sorted(models, key=lambda m: (m.module, m.type, m.name))
    w_name = max(20, max(len(m.name) for m in models) + 2)
    w_mod = 5
    w_type = 12
    w_size = 10
    w_fn = 40

    header = (f"{'MOD':<{w_mod}} {'TYPE':<{w_type}} "
              f"{'NAME':<{w_name}} {'SIZE':>{w_size}}  FUNCTION")
    print(header)
    print("-" * (len(header) + w_fn))

    last_module = None
    for m in models:
        if last_module is not None and m.module != last_module:
            print()
        last_module = m.module
        type_cn = TYPE_CN.get(m.type, m.type)[:w_type]
        name = m.name
        if len(name) > w_name:
            name = name[:w_name - 2] + ".."
        tags = ("  [" + ",".join(m.tags) + "]") if m.tags else ""
        fn = m.function
        if len(fn) > w_fn:
            fn = fn[:w_fn - 2] + ".."
        print(f"{m.module:<{w_mod}} {type_cn:<{w_type}} "
              f"{name:<{w_name}} {m.size_human:>{w_size}}  {fn}{tags}")


def print_info(m: Model):
    print("=" * 78)
    print(f" 模型详情: {m.name}")
    print("=" * 78)
    print(f"  Key         : {m.key}")
    print(f"  模块        : {m.module}")
    print(f"  类型        : {m.type} ({TYPE_CN.get(m.type, '?')})")
    print(f"  功能        : {m.function}")
    print(f"  路径        : {m.rel_path}")
    print(f"  绝对路径    : {m.abs_path}")
    print(f"  类型        : {'目录' if m.is_dir else '文件'}  "
          f"({m.file_count} 个文件)")
    print(f"  大小        : {m.size_human}  ({m.size_bytes} B)")
    print(f"  指纹        : {m.fingerprint}")
    if m.sha256_full:
        print(f"  SHA256      : {m.sha256_full}")
    print(f"  加入时间    : {m.added_at}")
    print(f"  最后扫描    : {m.last_seen}")
    if m.tags:
        print(f"  标签        : {', '.join(m.tags)}")
    if m.note:
        print(f"  备注        : {m.note}")
    print("-" * 78)
    print(" 介绍:")
    for line in (m.description or "（无）").splitlines():
        print(f"   {line}")
    print("=" * 78)


# ============================================================
# 命令：模型库
# ============================================================

def _require_model(db: ModelDB, name: str) -> Optional[Model]:
    matches = db.get_all(name)
    if not matches:
        print(f"  [错误] 找不到模型: {name}")
        return None
    if len(matches) > 1:
        print(f"  [提示] '{name}' 匹配到 {len(matches)} 个模型，使用第一个:")
        for m in matches:
            print(f"         - {m.key}")
    return matches[0]


def cmd_ls(db: ModelDB, module: Optional[str] = None):
    models = list(db.models.values())
    if module:
        models = [m for m in models if m.module.lower() == module.lower()]
    print()
    print(f" 共 {len(models)} 个模型  (上次扫描: {db.last_scan or '从未'})")
    print()
    print_table(models)
    print()


def cmd_find(db: ModelDB, keyword: str):
    kw = keyword.lower()
    models = [
        m for m in db.models.values()
        if (kw in m.name.lower()
            or kw in m.type.lower()
            or kw in m.function.lower()
            or kw in m.description.lower()
            or any(kw in t.lower() for t in m.tags))
    ]
    print()
    print(f" 找到 {len(models)} 个匹配 '{keyword}' 的模型")
    print()
    print_table(models)
    print()


def cmd_info(db: ModelDB, name: str):
    m = _require_model(db, name)
    if m is None:
        return
    print()
    print_info(m)
    print()


def cmd_scan(db: ModelDB):
    print(f"{_ts()} [Scan] 开始扫描...")
    t0 = time.time()
    scanner = Scanner(ROOT)
    scanned = scanner.scan_all()
    report = merge_scan(db, scanned)
    db.save()
    elapsed = time.time() - t0
    print(f"{_ts()} [Scan] 完成，耗时 {elapsed:.2f}s")
    print(f"       新增 {report['added']}，"
          f"更新 {report['updated']}，"
          f"删除 {report['removed']}")
    print(f"       当前共 {len(db.models)} 个模型")


def cmd_mv(db: ModelDB, name: str, dest: str):
    m = _require_model(db, name)
    if m is None:
        return
    src = Path(m.abs_path)
    if not src.exists():
        print(f"  [错误] 源路径不存在: {src}")
        return
    dest_path = Path(dest)
    if not dest_path.is_absolute():
        dest_path = ROOT / dest_path
    dest_path.mkdir(parents=True, exist_ok=True)
    target = dest_path / src.name
    if target.exists():
        print(f"  [错误] 目标已存在: {target}")
        return
    try:
        shutil.move(str(src), str(target))
        print(f"  [OK] 已移动: {src} → {target}")
    except Exception as e:
        print(f"  [错误] 移动失败: {type(e).__name__}: {e}")
        return
    db.remove(m.key)
    m.rel_path = target.relative_to(ROOT).as_posix()
    m.abs_path = str(target)
    m.key = f"{m.module}::{m.rel_path}"
    m.last_seen = now_str()
    db.upsert(m)
    db.save()


def cmd_rename(db: ModelDB, name: str, new_name: str):
    m = _require_model(db, name)
    if m is None:
        return
    src = Path(m.abs_path)
    if not src.exists():
        print(f"  [错误] 源路径不存在: {src}")
        return
    target = src.parent / new_name
    if target.exists():
        print(f"  [错误] 目标已存在: {target}")
        return
    try:
        src.rename(target)
        print(f"  [OK] 已重命名: {src.name} → {target.name}")
    except Exception as e:
        print(f"  [错误] 重命名失败: {type(e).__name__}: {e}")
        return
    db.remove(m.key)
    m.name = new_name
    m.rel_path = target.relative_to(ROOT).as_posix()
    m.abs_path = str(target)
    m.key = f"{m.module}::{m.rel_path}"
    m.last_seen = now_str()
    db.upsert(m)
    db.save()


def cmd_backup(db: ModelDB, name: str, dest: Optional[str] = None):
    m = _require_model(db, name)
    if m is None:
        return
    src = Path(m.abs_path)
    if not src.exists():
        print(f"  [错误] 源路径不存在: {src}")
        return
    if dest:
        dest_dir = Path(dest)
        if not dest_dir.is_absolute():
            dest_dir = ROOT / dest_dir
    else:
        dest_dir = BACKUP_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    target = dest_dir / f"{src.name}.{ts}"
    print(f"  备份中: {m.size_human}...")
    try:
        if src.is_dir():
            shutil.copytree(str(src), str(target))
        else:
            shutil.copy2(str(src), str(target))
    except Exception as e:
        print(f"  [错误] 备份失败: {type(e).__name__}: {e}")
        return
    print(f"  [OK] 已备份: {src} → {target}")


def cmd_tag(db: ModelDB, name: str, tags: list[str]):
    m = _require_model(db, name)
    if m is None:
        return
    for t in tags:
        if t not in m.tags:
            m.tags.append(t)
    db.save()
    print(f"  [OK] {m.name} 标签: {', '.join(m.tags)}")


def cmd_untag(db: ModelDB, name: str, tags: list[str]):
    m = _require_model(db, name)
    if m is None:
        return
    for t in tags:
        if t in m.tags:
            m.tags.remove(t)
    db.save()
    print(f"  [OK] {m.name} 标签: {', '.join(m.tags) or '(无)'}")


def cmd_sha(db: ModelDB, name: str, full: bool = False):
    m = _require_model(db, name)
    if m is None:
        return
    src = Path(m.abs_path)
    if not src.exists():
        print(f"  [错误] 路径不存在: {src}")
        return
    print(f"  计算中 ({m.size_human})...")
    t0 = time.time()
    if full:
        m.sha256_full = full_sha256(src)
        print(f"  [OK] SHA256: {m.sha256_full}")
    else:
        m.fingerprint = quick_fingerprint(src)
        print(f"  [OK] 指纹: {m.fingerprint}")
    print(f"       耗时 {time.time() - t0:.2f}s")
    db.save()


def cmd_edit(db: ModelDB, name: str, key: str, value: str):
    m = _require_model(db, name)
    if m is None:
        return
    valid = {"name", "type", "function", "description", "note"}
    if key not in valid:
        print(f"  [错误] 可编辑字段: {', '.join(valid)}")
        return
    setattr(m, key, value)
    db.save()
    print(f"  [OK] {m.name}.{key} = {value[:60]}")


# ============================================================
# 命令：工作模型
# ============================================================

def _role_model_name(active: ActiveModels, role: str) -> Optional[str]:
    """返回当前角色的模型名（或 None）"""
    entry = active.get(role)
    if not entry:
        return None
    return entry.get("name")


def cmd_active(db: ModelDB, active: ActiveModels):
    """显示当前工作模型"""
    print()
    print("=" * 78)
    print(" 当前工作模型")
    print("=" * 78)
    print(f"  更新时间: {active.updated_at or '(从未)'}")
    print()
    print(f"  {'ROLE':<18s} {'MODULE':<5s} {'NAME':<45s} {'状态':<10s}")
    print("  " + "-" * 78)

    for role, (module, expect_type, desc) in ROLES.items():
        name = _role_model_name(active, role)

        if name is None:
            print(f"  {role:<18s} {module:<5s} {'(未设置)':<45s} {'?':<10s}")
            continue

        # 从 registry 里找实际记录
        m = db.get(name)
        if m is None:
            status = "未注册"
            name_disp = name
        else:
            # 类型匹配检查
            if m.type == expect_type:
                status = "OK"
            else:
                status = f"类型不符"
            name_disp = m.name

        if len(name_disp) > 45:
            name_disp = name_disp[:43] + ".."

        print(f"  {role:<18s} {module:<5s} {name_disp:<45s} {status:<10s}")

    print("=" * 78)
    print()


def cmd_use(db: ModelDB, active: ActiveModels,
            role: str, model_name: str):
    """设置某角色的工作模型"""
    if role not in ROLES:
        print(f"  [错误] 未知角色: {role}")
        print(f"         可用角色: {', '.join(ROLES.keys())}")
        return

    module, expect_type, desc = ROLES[role]

    # 从 registry 查
    matches = db.get_all(model_name)
    if not matches:
        print(f"  [错误] registry 里找不到模型: {model_name}")
        print(f"         先用 'scan' 重新扫描，或用 'ls' 查看可用模型")
        return

    if len(matches) > 1:
        print(f"  [提示] '{model_name}' 匹配到多个，使用第一个")
    m = matches[0]

    # 模块一致性检查
    if m.module != module:
        print(f"  [错误] 模块不匹配: {m.module} vs {role.split('.')[0]}")
        return

    # 类型提示
    if m.type != expect_type:
        print(f"  [警告] 类型不完全匹配:")
        print(f"         角色期望: {expect_type} ({TYPE_CN.get(expect_type, '?')})")
        print(f"         模型类型: {m.type} ({TYPE_CN.get(m.type, '?')})")

    # 设置
    active.set(role, m)
    active.save()

    # 显示结果
    print(f"  [OK] {role} → {m.name}")
    print(f"       路径: {m.rel_path}")
    print(f"       大小: {m.size_human}")


def cmd_roles():
    """列出所有角色"""
    print()
    print("=" * 78)
    print(" 可用角色")
    print("=" * 78)
    print(f"  {'ROLE':<18s} {'MODULE':<5s} {'期望类型':<16s} 说明")
    print("  " + "-" * 78)
    for role, (module, expect_type, desc) in ROLES.items():
        type_cn = TYPE_CN.get(expect_type, expect_type)
        print(f"  {role:<18s} {module:<5s} {type_cn:<16s} {desc}")
    print("=" * 78)
    print()


# ============================================================
# 命令：快照
# ============================================================

def cmd_snapshot(db: ModelDB, active: ActiveModels,
                 snaps: Snapshots, name: Optional[str] = None,
                 meta: Optional[dict] = None):
    """保存当前工作模型为快照"""
    if not name:
        # 自动生成名字
        name = time.strftime("snap_%Y%m%d_%H%M%S")
        print(f"  [提示] 未指定名字，自动使用: {name}")
    if snaps.exists(name):
        try:
            ans = input(f"  快照 '{name}' 已存在，覆盖？[y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n  [取消]")
            return
        if ans not in ("y", "yes"):
            print("  [取消]")
            return

    p = snaps.save(name, active, meta=meta)
    print(f"  [OK] 快照已保存: {p}")
    print(f"       包含 {len(active.active)} 个角色")


def cmd_snapshots(snaps: Snapshots):
    """列出所有快照"""
    items = snaps.list()
    print()
    print(f" 快照目录: {snaps.path}")
    print(f" 共 {len(items)} 个快照")
    print()

    if not items:
        print("  (无快照)")
        print()
        return

    print(f"  {'#':<3s} {'名称':<30s} {'时间':<20s} {'角色数':<6s} 内容")
    print("  " + "-" * 100)
    for i, item in enumerate(items):
        active = item["active"]
        n = len(active)
        names = [v.get("name", "?") for v in active.values()][:2]
        summary = " | ".join(names)
        if n > 2:
            summary += f" | ... (+{n-2})"
        if len(summary) > 50:
            summary = summary[:48] + ".."
        print(f"  {i:<3d} {item['name']:<30s} {item['saved_at']:<20s} "
              f"{n:<6d} {summary}")
    print()


def cmd_snapshot_info(snaps: Snapshots, name: str):
    """查看快照详情"""
    data = snaps.load(name)
    if data is None:
        print(f"  [错误] 快照不存在: {name}")
        return

    print()
    print("=" * 78)
    print(f" 快照详情: {name}")
    print("=" * 78)
    print(f"  保存时间: {data.get('saved_at', '?')}")
    meta = data.get("meta", {})
    if meta:
        print(f"  元信息:")
        for k, v in meta.items():
            print(f"    {k}: {v}")
    print()
    print(f"  {'ROLE':<18s} {'MODULE':<5s} {'NAME':<45s}")
    print("  " + "-" * 78)
    for role in ROLES:
        entry = data.get("active", {}).get(role)
        if not entry:
            print(f"  {role:<18s} {'—':<5s} {'(未设置)':<45s}")
            continue
        name_disp = entry.get("name", "?")
        if len(name_disp) > 45:
            name_disp = name_disp[:43] + ".."
        print(f"  {role:<18s} {entry.get('module', '?'):<5s} {name_disp:<45s}")
    print("=" * 78)
    print()


def cmd_load(db: ModelDB, active: ActiveModels,
             snaps: Snapshots, name: str):
    """从快照恢复"""
    data = snaps.load(name)
    if data is None:
        print(f"  [错误] 快照不存在: {name}")
        return

    active.load_from_snapshot(data)
    active.save()

    print(f"  [OK] 已从快照 '{name}' 恢复")
    print(f"       恢复 {len(active.active)} 个角色")
    # 显示
    cmd_active(db, active)


def cmd_reset(db: ModelDB, active: ActiveModels, snaps: Snapshots):
    """恢复出厂默认"""
    print()
    print("  恢复出厂默认...")
    active.active = {}
    for role, name in DEFAULT_ACTIVE.items():
        m = db.get(name)
        if m is not None:
            active.set(role, m)
        else:
            active.set_by_name(role, name)
    active.save()
    print(f"  [OK] 已恢复出厂默认（{len(active.active)} 个角色）")
    cmd_active(db, active)


def cmd_export(active: ActiveModels, snaps: Snapshots,
               name: str, dest: str):
    """导出快照到文件"""
    # 如果 name 是 "current"，导出当前 active
    if name == "current":
        p = Path(dest)
        if not p.is_absolute():
            p = ROOT / p
        data = active.to_snapshot_dict()
        data["name"] = "current"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"  [OK] 已导出当前工作模型到: {p}")
        except Exception as e:
            print(f"  [错误] 导出失败: {e}")
        return

    # 否则从快照导出
    p = Path(dest)
    if not p.is_absolute():
        p = ROOT / p
    if snaps.export_to(name, p):
        print(f"  [OK] 已导出快照 '{name}' 到: {p}")
    else:
        print(f"  [错误] 快照不存在: {name}")


def cmd_import(db: ModelDB, active: ActiveModels,
               snaps: Snapshots, file: str, name: Optional[str] = None):
    """从文件导入快照"""
    p = Path(file)
    if not p.is_absolute():
        p = ROOT / p
    result = snaps.import_from(p, name=name)
    if result:
        print(f"  [OK] 已导入为快照: {result}")
        print(f"       用 'load {result}' 应用，"
              f"或 'snapshot-info {result}' 查看")


def cmd_delete_snapshot(snaps: Snapshots, name: str):
    """删除快照"""
    if not snaps.exists(name):
        print(f"  [错误] 快照不存在: {name}")
        return
    try:
        ans = input(f"  确认删除快照 '{name}'？[y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n  [取消]")
        return
    if ans not in ("y", "yes"):
        print("  [取消]")
        return
    if snaps.delete(name):
        print(f"  [OK] 已删除: {name}")

# ============================================================
# 命令：环境自检
# ============================================================

def cmd_doctor(db: ModelDB, fix: bool = False,
               sections: Optional[list[str]] = None):
    """执行环境自检"""
    if env_check is None:
        print("  [错误] 未找到 env_check 模块")
        print(f"         请确认 {ROOT / 'env_check.py'} 存在")
        return
    print()
    errors, _ = env_check.run_doctor(
        root=ROOT,
        fix=fix,
        sections=sections,
        verbose=True,
    )
    if errors:
        print()
        print(f"  [提示] 有 {errors} 个错误需要修复。")
        if not fix:
            print(f"         可以运行 'doctor --fix' 尝试自动修复。")
    print()

# ============================================================
# 首次运行：确保默认工作模型
# ============================================================

def ensure_default_snapshot(db: ModelDB, active: ActiveModels,
                             snaps: Snapshots):
    """首次运行创建默认快照"""
    # 1. 确保 active_models.json
    if not active.active:
        print(f"{_ts()} [Manager] 初始化工作模型（出厂默认）")
        for role, name in DEFAULT_ACTIVE.items():
            m = db.get(name)
            if m is not None:
                active.set(role, m)
            else:
                active.set_by_name(role, name)
        active.save()

    # 2. 确保 default 快照
    if not snaps.exists(DEFAULT_SNAPSHOT_NAME):
        print(f"{_ts()} [Manager] 创建出厂默认快照: {DEFAULT_SNAPSHOT_NAME}")
        snaps.save(DEFAULT_SNAPSHOT_NAME, active,
                   meta={"desc": "出厂默认工作模型"})


# ============================================================
# 交互 shell
# ============================================================

HELP_TEXT = """
【模型库】
  ls [module]          列出模型（module: cv / asr）
  find <keyword>       按关键词过滤
  info <name>          查看模型详情
  scan                 重新扫描所有模型
  mv <name> <dir>      移动到指定目录
  rename <n> <new>     重命名
  backup <name> [dir]  备份（默认 data/model_backups/）
  tag <name> <t>...    添加标签
  untag <name> <t>...  移除标签
  sha <name> [--full]  重新计算指纹
  edit <name> <k> <v>  编辑字段

【工作模型】
  active               显示当前工作模型
  roles                列出所有角色
  use <role> <model>   切换某角色的工作模型
                       例: use ASR.stream_asr sensevoice
【快照】
  snapshot [name]      保存当前工作模型为快照
  snapshots            列出所有快照
  snapshot-info <name> 查看快照详情
  snapshot-delete <n>  删除快照
  load <name>          从快照恢复（'default' 恢复出厂）
  reset                恢复出厂默认

【导入导出】
  export <file> [snap] 导出快照到文件（snap 省略则导出当前）
  import <file> [name] 从文件导入快照

【环境自检】
  doctor               环境自检（Python 包 / 路径 / 硬编码 / 端口）
  doctor --fix         环境自检 + 自动修复（创建目录等）
  doctor packages      只查 Python 包
  doctor paths         只查目录结构
  doctor hardcoded     只查硬编码路径
  doctor ports         只查端口占用

  help                 显示帮助
  exit / quit          退出
"""

def interactive_shell(db: ModelDB, active: ActiveModels,
                      snaps: Snapshots):
    print()
    print("=" * 78)
    print(" 家庭助手 · 模型管理器")
    print("=" * 78)
    print(f" 项目: {ROOT}")
    print(f" 模型库: {db.json_path}")
    print(f" 工作模型: {active.path}")
    print(f" 快照目录: {snaps.path}")
    print(f" 模型数: {len(db.models)}")
    print(f" 上次扫描: {db.last_scan or '(从未)'}")
    print("=" * 78)
    print(" 输入 help 查看命令，exit 退出")
    print()

    while True:
        try:
            line = input("mm> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not line:
            continue

        parts = line.split()
        cmd = parts[0].lower()
        args = parts[1:]

        try:
            if cmd in ("exit", "quit", "q"):
                break

            elif cmd in ("help", "h", "?"):
                print(HELP_TEXT)

            # ---------- 模型库 ----------
            elif cmd == "ls":
                cmd_ls(db, args[0] if args else None)

            elif cmd == "find":
                if not args:
                    print("  用法: find <keyword>")
                else:
                    cmd_find(db, " ".join(args))

            elif cmd == "info":
                if not args:
                    print("  用法: info <name>")
                else:
                    cmd_info(db, " ".join(args))

            elif cmd == "scan":
                cmd_scan(db)

            elif cmd == "mv":
                if len(args) < 2:
                    print("  用法: mv <name> <dest_dir>")
                else:
                    cmd_mv(db, args[0], args[1])

            elif cmd == "rename":
                if len(args) < 2:
                    print("  用法: rename <name> <new_name>")
                else:
                    cmd_rename(db, args[0], args[1])

            elif cmd == "backup":
                if not args:
                    print("  用法: backup <name> [dest_dir]")
                else:
                    cmd_backup(db, args[0], args[1] if len(args) > 1 else None)

            elif cmd == "tag":
                if len(args) < 2:
                    print("  用法: tag <name> <tag1> [tag2] ...")
                else:
                    cmd_tag(db, args[0], args[1:])

            elif cmd == "untag":
                if len(args) < 2:
                    print("  用法: untag <name> <tag1> [tag2] ...")
                else:
                    cmd_untag(db, args[0], args[1:])

            elif cmd == "sha":
                if not args:
                    print("  用法: sha <name> [--full]")
                else:
                    full = "--full" in args
                    name = next((a for a in args if not a.startswith("--")), None)
                    if name:
                        cmd_sha(db, name, full=full)

            elif cmd == "edit":
                if len(args) < 3:
                    print("  用法: edit <name> <key> <value>")
                else:
                    cmd_edit(db, args[0], args[1], " ".join(args[2:]))

            # ---------- 工作模型 ----------
            elif cmd == "active":
                cmd_active(db, active)

            elif cmd == "roles":
                cmd_roles()

            elif cmd == "use":
                if len(args) < 2:
                    print("  用法: use <role> <model>")
                    print("  提示: 用 'roles' 查看可用角色")
                else:
                    cmd_use(db, active, args[0], " ".join(args[1:]))

            # ---------- 快照 ----------
            elif cmd == "snapshot" or cmd == "snap":
                name = args[0] if args else None
                cmd_snapshot(db, active, snaps, name=name)

            elif cmd == "snapshots":
                cmd_snapshots(snaps)

            elif cmd == "snapshot-info":
                if not args:
                    print("  用法: snapshot-info <name>")
                else:
                    cmd_snapshot_info(snaps, " ".join(args))

            elif cmd == "snapshot-delete":
                if not args:
                    print("  用法: snapshot-delete <name>")
                else:
                    cmd_delete_snapshot(snaps, " ".join(args))

            elif cmd == "load":
                if not args:
                    print("  用法: load <snapshot_name>")
                    print("  提示: 用 'snapshots' 查看可用快照")
                else:
                    cmd_load(db, active, snaps, " ".join(args))

            elif cmd == "reset":
                cmd_reset(db, active, snaps)

            # ---------- 导入导出 ----------
            elif cmd == "export":
                if not args:
                    print("  用法: export <file> [snapshot_name]")
                else:
                    snap_name = args[1] if len(args) > 1 else "current"
                    cmd_export(active, snaps, snap_name, args[0])

            elif cmd == "import":
                if not args:
                    print("  用法: import <file> [name]")
                else:
                    cmd_import(db, active, snaps, args[0],
                               args[1] if len(args) > 1 else None)

            # ---------- 环境自检 ----------
            elif cmd == "doctor" or cmd == "check" or cmd == "diag":
                do_fix = "--fix" in args
                sections = None
                for a in args:
                    if a.startswith("--section="):
                        sections = [a.split("=", 1)[1]]
                    elif a in ("packages", "paths", "hardcoded", "ports"):
                        sections = [a]
                cmd_doctor(db, fix=do_fix, sections=sections)

            else:
                print(f"  [错误] 未知命令: {cmd}  (输入 help 查看帮助)")

        except Exception as e:
            print(f"  [异常] {type(e).__name__}: {e}")

    print()
    print(f"{_ts()} 再见")
    print()

# ============================================================
# 命令行入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="家庭助手模型管理器（含工作模型管理）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=HELP_TEXT,
    )
    parser.add_argument("--json", default=str(REGISTRY_FILE))
    parser.add_argument("--active", default=str(ACTIVE_FILE))
    parser.add_argument("--no-autoscan", action="store_true")

    sub = parser.add_subparsers(dest="cmd")

    # ---- 模型库 ----
    p_ls = sub.add_parser("ls")
    p_ls.add_argument("module", nargs="?", default=None)

    p_find = sub.add_parser("find")
    p_find.add_argument("keyword")

    p_info = sub.add_parser("info")
    p_info.add_argument("name")

    sub.add_parser("scan")

    p_mv = sub.add_parser("mv")
    p_mv.add_argument("name")
    p_mv.add_argument("dest")

    p_ren = sub.add_parser("rename")
    p_ren.add_argument("name")
    p_ren.add_argument("new_name")

    p_bak = sub.add_parser("backup")
    p_bak.add_argument("name")
    p_bak.add_argument("dest", nargs="?", default=None)

    p_tag = sub.add_parser("tag")
    p_tag.add_argument("name")
    p_tag.add_argument("tags", nargs="+")

    p_untag = sub.add_parser("untag")
    p_untag.add_argument("name")
    p_untag.add_argument("tags", nargs="+")

    p_sha = sub.add_parser("sha")
    p_sha.add_argument("name")
    p_sha.add_argument("--full", action="store_true")

    p_edit = sub.add_parser("edit")
    p_edit.add_argument("name")
    p_edit.add_argument("key")
    p_edit.add_argument("value")

    # ---- 工作模型 ----
    sub.add_parser("active", help="显示当前工作模型")
    sub.add_parser("roles", help="列出所有角色")

    p_use = sub.add_parser("use", help="切换工作模型")
    p_use.add_argument("role")
    p_use.add_argument("model")

    # ---- 快照 ----
    p_snap = sub.add_parser("snapshot", help="保存快照")
    p_snap.add_argument("name", nargs="?", default=None)

    sub.add_parser("snapshots", help="列出快照")

    p_si = sub.add_parser("snapshot-info")
    p_si.add_argument("name")

    p_sd = sub.add_parser("snapshot-delete")
    p_sd.add_argument("name")

    p_load = sub.add_parser("load", help="从快照恢复")
    p_load.add_argument("name")

    sub.add_parser("reset", help="恢复出厂默认")

    # ---- 导入导出 ----
    p_exp = sub.add_parser("export", help="导出快照")
    p_exp.add_argument("dest", help="目标文件")
    p_exp.add_argument("snapshot", nargs="?", default="current",
                       help="快照名（默认 current）")

    p_imp = sub.add_parser("import", help="导入快照")
    p_imp.add_argument("file")
    p_imp.add_argument("name", nargs="?", default=None)

    # ---- 环境自检 ----
    p_doc = sub.add_parser("doctor", help="环境自检")
    p_doc.add_argument("--fix", action="store_true",
                       help="自动修复")
    p_doc.add_argument("--section", action="append",
                       choices=["packages", "paths", "hardcoded", "ports"],
                       help="只检查指定段")

    args = parser.parse_args()

    # ---- 加载 ----
    db = ModelDB(Path(args.json))
    db.load()

    active = ActiveModels(Path(args.active))
    active.load()

    snaps = Snapshots(SNAPSHOT_DIR)

    # ---- 自动扫描 ----
    if (not args.no_autoscan
            and (args.cmd is None or args.cmd == "scan")):
        if args.cmd != "scan":
            # 首次或交互模式：扫描
            if not db.last_scan:
                print(f"{_ts()} [Manager] 首次扫描...")
                cmd_scan(db)
        else:
            cmd_scan(db)
            return

    # ---- 首次创建默认工作模型 ----
    ensure_default_snapshot(db, active, snaps)

    # ---- 分发 ----
    if args.cmd is None:
        interactive_shell(db, active, snaps)
        return

    if args.cmd == "ls":
        cmd_ls(db, args.module)
    elif args.cmd == "find":
        cmd_find(db, args.keyword)
    elif args.cmd == "info":
        cmd_info(db, args.name)
    elif args.cmd == "mv":
        cmd_mv(db, args.name, args.dest)
    elif args.cmd == "rename":
        cmd_rename(db, args.name, args.new_name)
    elif args.cmd == "backup":
        cmd_backup(db, args.name, args.dest)
    elif args.cmd == "tag":
        cmd_tag(db, args.name, args.tags)
    elif args.cmd == "untag":
        cmd_untag(db, args.name, args.tags)
    elif args.cmd == "sha":
        cmd_sha(db, args.name, full=args.full)
    elif args.cmd == "edit":
        cmd_edit(db, args.name, args.key, args.value)
    elif args.cmd == "active":
        cmd_active(db, active)
    elif args.cmd == "roles":
        cmd_roles()
    elif args.cmd == "use":
        cmd_use(db, active, args.role, args.model)
    elif args.cmd == "snapshot":
        cmd_snapshot(db, active, snaps, name=args.name)
    elif args.cmd == "snapshots":
        cmd_snapshots(snaps)
    elif args.cmd == "snapshot-info":
        cmd_snapshot_info(snaps, args.name)
    elif args.cmd == "snapshot-delete":
        cmd_delete_snapshot(snaps, args.name)
    elif args.cmd == "load":
        cmd_load(db, active, snaps, args.name)
    elif args.cmd == "reset":
        cmd_reset(db, active, snaps)
    elif args.cmd == "export":
        cmd_export(active, snaps, args.snapshot, args.dest)
    elif args.cmd == "import":
        cmd_import(db, active, snaps, args.file, args.name)
    elif args.cmd == "doctor":
        cmd_doctor(db, fix=args.fix, sections=args.section)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")
    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}")
        raise